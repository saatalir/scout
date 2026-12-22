"""V2 Q9 — the conventions in which the vision role gives a position on a screenshot.

A convention belongs to the model (some answer on a 0–1000 grid, some in pixels), so it is a setting,
`SCOUT_VISION_COORDS`, and every convention is one entry in `CONVENTIONS`. An entry says:

- how the prompt asks for the centre of a target (`ask`), and how a question names a point (`phrase`);
- whether an answer is in range (`in_range`);
- how an answer maps to screenshot pixels (`to_pixels`) and back (`from_pixels`);
- the extent of its space on a w×h image (`bounds`: the far edges, so a rectangle's size maps to pixels; V2 C2/C5).

The conversions are plain functions of a point and an image size, with no hidden state, so a caller can locate on a
crop of the screen and map the point back (V2 C8). Adding a convention (for example 0–1 fractions) is one new entry.
This module imports nothing from Scout, so `scout.config` can take the allowed names from it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

DEFAULT = "grid"
GRID = 1000                 # the grid's last value on both axes


@dataclass(frozen=True)
class Convention:
    name: str
    ask: Callable[[int, int], str]                            # (w, h) → the sentence asking for the centre
    phrase: Callable[[float, float], str]                     # (x, y) in this convention → "at …" for a question
    in_range: Callable[[float, float, int, int], bool]        # (x, y, w, h): is the answer on the screenshot?
    to_pixels: Callable[[float, float, int, int], tuple[int, int]]     # (x, y, w, h) → screenshot pixels
    from_pixels: Callable[[int, int, int, int], tuple[float, float]]   # (px, py, w, h) → this convention
    range_text: Callable[[int, int], str]                     # (w, h) → the valid range, for a miss
    number: str = "<int>"                                     # the placeholder for a value in the reply's JSON
    # (w, h) → the far edges of the convention's space, where a rectangle that covers the whole image ends; None: the
    # convention has no rectangles (C5's crops and C2's `Mapping.shot_rect` refuse it)
    bounds: Callable[[int, int], tuple[float, float]] | None = None


def _grid_to_pixels(x: float, y: float, w: int, h: int) -> tuple[int, int]:
    return round(x * (w - 1) / GRID), round(y * (h - 1) / GRID)


def _grid_from_pixels(px: int, py: int, w: int, h: int) -> tuple[int, int]:
    return (round(px * GRID / (w - 1)) if w > 1 else 0), (round(py * GRID / (h - 1)) if h > 1 else 0)


GRID_CONVENTION = Convention(
    name="grid",
    ask=lambda w, h: (f"Give the position of its centre as coordinates on a 0-{GRID} grid on both axes: "
                      f"(0, 0) is the top left corner of the screenshot and ({GRID}, {GRID}) the bottom right."),
    phrase=lambda x, y: f"at ({x:.0f}, {y:.0f}) on a 0-{GRID} grid ((0, 0) top left, ({GRID}, {GRID}) bottom right)",
    in_range=lambda x, y, w, h: 0 <= x <= GRID and 0 <= y <= GRID,
    to_pixels=_grid_to_pixels,
    from_pixels=_grid_from_pixels,
    range_text=lambda w, h: f"the 0-{GRID} grid",
    bounds=lambda w, h: (GRID, GRID),
)

PIXELS_CONVENTION = Convention(
    name="pixels",
    ask=lambda w, h: f"The screenshot is {w}x{h} pixels. Give the pixel coordinates of its centre.",
    phrase=lambda x, y: f"at pixel ({x:.0f}, {y:.0f})",
    in_range=lambda x, y, w, h: 0 <= round(x) < w and 0 <= round(y) < h,
    to_pixels=lambda x, y, w, h: (round(x), round(y)),
    from_pixels=lambda px, py, w, h: (px, py),
    range_text=lambda w, h: f"the {w}x{h} screen",
    bounds=lambda w, h: (w, h),
)

CONVENTIONS: dict[str, Convention] = {c.name: c for c in (GRID_CONVENTION, PIXELS_CONVENTION)}


def convention(name: str) -> Convention:
    """The convention called `name`; an unknown name is an error that lists the known ones."""
    try:
        return CONVENTIONS[name]
    except KeyError:
        raise ValueError(f"unknown vision coordinate convention {name!r}; use one of "
                         f"{', '.join(repr(n) for n in CONVENTIONS)}") from None


def to_pixels(name: str, x: float, y: float, w: int, h: int) -> tuple[int, int]:
    """A point answered in convention `name` on a w×h image → pixels of that image."""
    return convention(name).to_pixels(x, y, w, h)


def from_pixels(name: str, px: int, py: int, w: int, h: int) -> tuple[float, float]:
    """Pixels of a w×h image → the same point in convention `name`."""
    return convention(name).from_pixels(px, py, w, h)
