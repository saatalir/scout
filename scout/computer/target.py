"""V2 C8 — described targets: `click "the blue Save button"`, `point "…"`.

Ported in design from Freefall's pointer lane, `src/freefall/point/` (https://github.com/walidboulanouar/freefall,
commit 67d3757, MIT licence; see LICENSES/freefall-MIT.txt): the planner names a target in words and something
faster finds it; what is found becomes an ordinary line that goes through the gate like any other. Freefall hands the
instruction to a pointer model (Dexter) that streams mouse steps; Scout finds one point, through its own vision role
(rule 1: roles, never model names), and the line keeps its verb.

**The ways of finding a target are one table**, `FINDERS`, tried in order; each answers Found, Miss, or None (it
cannot decide: the next one is asked):

1. `element`: when exactly one element of the table read just before the line has a name the description holds
   (its words in order) and, if the description names a role ("button", "link", "field" …: `ROLE_WORDS`), that
   role, its centre is used and no model is asked.
2. `vision`: the vision role locates it twice (`vision.locate`): on the whole frame, then on a full-resolution crop
   around the first answer (C5's `Capturer.inspect`; the crop's own mapping takes the second answer back to the
   screen). The second answer decides. When the two disagree by more than the crop allows (`REFINE_TOLERANCE` of the
   crop's size), or the element there agrees neither with what the vision role read nor with the description
   (`vision.labels_agree`), it is a miss that says what was found instead.

A CAPTCHA is refused: a description that names one, or a vision answer that reports one, is a miss with
`captcha=True` (Scout never solves one; the answer is hand_to_human). The point found goes back to the driver as a
normal line (scout/computer/driver.py), judged there on a fresh read before it runs.

A new way of finding a target is one `Finder` in `FINDERS`, in its place in the order.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from .. import vision
from . import commands as c
from . import gate as g
from .backend import Element

CROP_SHARE = 0.25                 # the refining crop's side, as a share of the frame's longer side …
CROP_MIN = 160                    # … at least this many frame pixels
REFINE_TOLERANCE = 0.375          # the second answer may lie this share of the crop's size from the first, at most

# Words a description uses for a role → the roles (as `gate._role` reads them) or role kinds it means.
ROLE_WORDS: dict[str, frozenset[str]] = {
    "button": frozenset({"push button", "button", "toggle button", "split button", "push button menu",
                         "axbutton"}),
    "link": frozenset({"link", "axlink"}),
    "tab": frozenset({"page tab", "tab"}),
    "menu": frozenset({"menu", "menu item", "axmenuitem", "check menu item", "radio menu item"}),
    "checkbox": frozenset({g.CHECK}),
    "check box": frozenset({g.CHECK}),
    "radio": frozenset({g.CHECK}),
    "switch": frozenset({g.CHECK}),
    "field": frozenset({g.LINE, g.SEARCH, g.MESSAGE, g.DOCUMENT}),
    "box": frozenset({g.LINE, g.SEARCH, g.MESSAGE, g.CHECK}),
    "entry": frozenset({g.LINE, g.SEARCH}),
    "input": frozenset({g.LINE, g.SEARCH, g.MESSAGE}),
    "icon": frozenset({"icon", "image"}),
    "item": frozenset({"list item", "tree item", "table cell", "menu item"}),
}


@dataclass(frozen=True)
class Found:
    pos: tuple[float, float]              # the event position (the backend's screen coordinates)
    how: str                              # the finder's name
    element: Element | None = None        # the element there, when known
    label: str = ""                       # what the vision role read there, when it was asked
    calls: int = 0                        # model calls it took

    def text(self) -> str:
        what = g.describe(self.element) if self.element is not None else (repr(self.label) if self.label else "it")
        return f"found {what} by the {'element table' if self.how == 'element' else self.how + ' role'}"


@dataclass(frozen=True)
class Miss:
    reason: str
    captcha: bool = False
    calls: int = 0


@dataclass
class Context:
    """What a finder has: the description, the situation read just before the line (the element table, the
    mappings), a fresh frame on demand (`look`: C5's `Capturer.look`), the crop (`inspect`), the model client and the
    vision role's convention."""
    description: str
    situation: g.Situation
    look: Callable[[], Any] | None = None
    inspect: Callable[[c.Rect, Any], Any] | None = None
    llm: Any = None
    coords: str | None = None
    calls: int = field(default=0)


def _words(text: str) -> list[str]:
    return re.sub(r"[^\w\s]|_", " ", str(text or "").lower()).split()


def _role_wanted(words: list[str]) -> frozenset[str] | None:
    joined = " ".join(words)
    wanted = None
    for word, roles in ROLE_WORDS.items():
        if re.search(rf"(?<!\w){re.escape(word)}(?:es|s)?(?!\w)", joined):
            wanted = roles if wanted is None else wanted | roles
    return wanted


def _role_ok(el: Element, wanted: frozenset[str] | None) -> bool:
    return wanted is None or g._role(el) in wanted or g.role_kind(el) in wanted


def _centre(el: Element) -> tuple[float, float]:
    x, y, w, h = el.rect
    return x + w / 2, y + h / 2


def _to_screen(situation: g.Situation, src: tuple[float, float]) -> tuple[float, float] | None:
    """A point of the element table (the backend's full-resolution pixels) → the event position."""
    m = situation.source or situation.mapping
    if m is None:
        return None
    try:
        return m.to_screen(*src)
    except Exception:  # noqa: BLE001 - off the capture: no position
        return None


def by_element(ctx: Context) -> Found | Miss | None:
    """Exactly one named element whose name the description holds (and whose role it names, if it names one)."""
    s = ctx.situation
    if not s.readable:
        return None
    words = _words(ctx.description)
    wanted = _role_wanted(words)
    hits = []
    for el in s.elements or ():
        name = _words(el.name)
        if not name or not el.enabled or g.role_kind(el) == g.CONTAINER or len(el.rect) != 4 or el.rect[2] <= 0:
            continue
        if vision._contains(words, name) and _role_ok(el, wanted):
            hits.append(el)
    if len(hits) != 1:
        return None
    pos = _to_screen(s, _centre(hits[0]))
    return None if pos is None else Found(pos, "element", hits[0])


def _vision_point(answer: dict) -> tuple[int, int] | Miss | None:
    if answer.get("captcha"):
        return Miss("the vision role reports a CAPTCHA or bot check on the screen: Scout never solves one; "
                    "hand_to_human", captcha=True)
    if "x" not in answer:
        return None
    return int(answer["x"]), int(answer["y"])


def _crop_rect(x: int, y: int, w: int, h: int) -> c.Rect:
    side = max(CROP_MIN, round(max(w, h) * CROP_SHARE))
    cw, ch = min(side, w), min(side, h)
    x0 = min(max(0, x - cw // 2), w - cw)
    y0 = min(max(0, y - ch // 2), h - ch)
    return c.Rect(x0, y0, cw, ch, "pixels")


def by_vision(ctx: Context) -> Found | Miss | None:
    """The vision role on the whole frame, then on a full-resolution crop around its answer; the second decides."""
    if ctx.llm is None or ctx.look is None or ctx.inspect is None:
        return Miss("there is no vision role to find a described target here; give X Y or an element (#N)")
    shot = ctx.look()
    first = vision.locate(ctx.llm, shot.png, ctx.description, ctx.coords)
    ctx.calls += 1
    p = _vision_point(first)
    if isinstance(p, Miss):
        return p
    if p is None:
        return Miss(f"the vision role did not find {ctx.description!r}: {first.get('missing') or 'not found'}",
                    calls=ctx.calls)
    x, y = p
    rect = _crop_rect(x, y, shot.width, shot.height)
    crop = ctx.inspect(rect, shot)
    second = vision.locate(ctx.llm, crop.png, ctx.description, ctx.coords)
    ctx.calls += 1
    q = _vision_point(second)
    if isinstance(q, Miss):
        return q
    if q is None:
        return Miss(f"the second look, on a zoomed crop around ({x}, {y}), did not find {ctx.description!r}: "
                    f"{second.get('missing') or 'not found'}", calls=ctx.calls)
    pos = crop.mapping.to_screen(*q)
    back = shot.mapping.to_shot(*pos)
    fx, fy, fw, fh = crop.frame_rect
    if back is None or abs(back[0] - x) > fw * REFINE_TOLERANCE or abs(back[1] - y) > fh * REFINE_TOLERANCE:
        return Miss(f"the two looks disagree: the whole frame put {ctx.description!r} at pixel ({x}, {y}), the "
                    f"zoomed crop at {back}; look again or describe it differently", calls=ctx.calls)
    label = str(second.get("label") or first.get("label") or "")
    here = ctx.situation.at_screen(pos)
    el = here[0] if isinstance(here, list) and here else None
    named = [e for e in here if e.name.strip()] if isinstance(here, list) else []
    if named:
        said = [t for t in (label, vision._target_label(ctx.description)) if t.strip()]
        if said and not any(vision.labels_agree(t, e.name) for t in said for e in named):
            return Miss(f"the vision role found {label or ctx.description!r} at pixel {back}, but the element there "
                        f"is {g.describe(named[0])}: nothing was done; describe the target differently, or use #N",
                        calls=ctx.calls)
        el = named[0]
    return Found(pos, "vision", el, label, ctx.calls)


@dataclass(frozen=True)
class Finder:
    name: str
    find: Callable[[Context], "Found | Miss | None"]
    doc: str = ""


FINDERS: tuple[Finder, ...] = (
    Finder("element", by_element, "exactly one element whose name and role the description holds: no model call"),
    Finder("vision", by_vision, "the vision role on the frame, then on a full-resolution crop; the second decides"),
)


def find(ctx: Context) -> Found | Miss:
    """The target, by the first finder that decides; a CAPTCHA in the description is refused before any."""
    if vision.CAPTCHA_WORDS.search(ctx.description):
        return Miss("the target is a CAPTCHA or bot check: Scout never solves one; hand_to_human", captcha=True)
    for f in FINDERS:
        got = f.find(ctx)
        if got is not None:
            return got
    return Miss(f"{ctx.description!r} was not found", calls=ctx.calls)
