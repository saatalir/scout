"""V2 C1 — command lines: what the model writes to act on a desktop, one command per line, parsed into typed
commands before anything runs.

Ported from Freefall's command grammar, `src/freefall/commands.py` (https://github.com/walidboulanouar/freefall,
MIT licence; see LICENSES/freefall-MIT.txt), redesigned for Scout: the verbs are one table, the limits named
constants, the coordinates in the convention the model was asked in (`scout/vision_coords.py`), and a turn that
holds a malformed line runs nothing.

    move X Y                   click X Y [left|right|middle] [x1|x2|x3]     double X Y
    drag X1 Y1 X2 Y2           scroll X Y DX DY                             type "text"
    press KEY[+KEY…]           hold KEY | release KEY | release all         wait MS (or 2s, 500ms)
    hold mouse [BUTTON]        release mouse [BUTTON]                       inspect X Y W H
    open "app, folder or link" copy X Y W H                                 point "the Apply button"
    done ["summary"]           note "text"
    press #N | type #N "text" | focus #N      (element N of the element table the model was shown this turn)

**Lines.** One command per line; `parse()` reads a whole turn. Blank lines, code fences and comment lines
(`# …`, `// …`) are skipped and do not count. The model's habits are accepted: bullets, numbering, backticks around
the line, smart quotes as a string's outer quotes, commas between numbers, `click(10, 20)`. Only \\n ends a line: a
control character or a separator (U+2028, U+2029, a vertical tab, a form feed, a raw \\r) anywhere on a line refuses
it (`line_problem`; a tab between words is the one exception). Numbers and ids are ASCII digits only. Anything else
that is not a command (an unknown verb, prose, a malformed line) is refused with a reason naming the line and what was
expected, and then **nothing in the turn runs** (`Turn.runnable` is empty): a later line may depend on the broken
one. Past `MAX_LINES` command lines, the rest are refused (`kind="limit"`) and the first `MAX_LINES` still parse and
may run.

**Verbs.** `VERBS` is one table, one entry per verb form: its name (one or two words, like `hold mouse`), when it
applies (the element forms apply when the arguments start with `#`), its syntax (quoted in refusals), its parser and
the command it produces. The first entry that matches decides, so specific forms come before general ones. A new
verb is one entry and, if it produces something new, one command class.

**Described targets** (V2 C8): where move, click, double and scroll take X Y, a description in quotes may stand
instead (`click "the blue Save button" right`); it is kept as a `Described` and replaced by a point just before its
line runs (`scout/computer/target.py`). `point "…"` only finds a target and says where it is.

**Coordinates** are kept as the model wrote them, in its convention (`grid`: 0–1000 on both axes; `pixels`: the
screenshot's pixels), and checked against that convention's range with the screenshot's size. They are converted to
screen positions only when planned (`scout/computer/events.py`), never here. A value out of range is refused, and a
boolean is never a coordinate (`Point`, the Q9 lesson). Scroll amounts (DX DY) are screenshot pixels in every
convention (Freefall's rule: an amount to scroll, not a place); positive DY scrolls down.

**Strings** are quoted ("…", '…', or the smart “…” and ‘…’; inside, every character is kept as written) with
the escapes \\n, \\t, \\", \\' and \\\\ (any other backslash stays as written). A line break in typed text exists
only as an explicit \\n; a raw control character is refused. Typed text with a line break is submit-like
(`Type.submits`): Enter submits a form or sends a message, so C3 treats it so.

**Keys** come from the key table (`scout/computer/keys.py`): platform-neutral names, aliases, chords. Spaces may
stand only around a `+`; `press d e l` is refused, never read as `del`.

**Open** takes one of three things (`OPEN_KINDS`), never a path: an http(s) link by Freefall's `open_links.py` rules
(`url_problem`), an app name (letters, digits, spaces, dots, hyphens, underscores; no option-like word, no `..`:
`app_problem`), or a known folder by name (`FOLDERS`, one table; the backend resolves it on its desktop).

**Typed text** never leaves its command's field: `Command.shown()` gives a `type` line by its length, and that is
what `raw`, a refusal (`shown_line`), a result and a dry run hold.
"""

from __future__ import annotations

import difflib
import math
import re
import unicodedata
import dataclasses
from dataclasses import dataclass, field
from typing import Any, Callable, ClassVar, Mapping

from urllib.parse import unquote, urlsplit

from .. import vision_coords
from ..sitematch import host_of
from . import keys as keytable

# ---------------------------------------------------------------------------------------------------- the limits
MAX_LINES = 6                 # command lines a turn; a 7th and beyond are refused, the first 6 still parse
MAX_WAIT_MS = 10_000          # wait ≤ 10 s
MAX_TYPE_CHARS = 2_000        # typed text, after escapes
MAX_CLICKS = 3                # click X Y x3 at most
MAX_SCROLL = 2**31 - 1        # |DX|, |DY| in screenshot pixels: Freefall's range (a 32-bit integer)
MAX_POINT_CHARS = 200         # point "…": one short description
MAX_OPEN_CHARS = 200          # open "…": an app, folder or URL
MAX_NOTE_CHARS = 500          # note "…" and done "…"
MIN_COPY = 8                  # copy X Y W H: W and H at least this, in the convention's units (smaller is a slip)
MAX_ELEMENT_ID = 100_000      # #N
BUTTONS = ("left", "right", "middle")
OPEN_SCHEMES = ("http", "https")    # open "…" with a scheme: only these (file:, javascript:, mailto: … are refused)
ESCAPES = {"n": "\n", "t": "\t", '"': '"', "'": "'", "\\": "\\"}
QUOTES = {'"': '"', "'": "'", "\u201c": "\u201d", "\u2018": "\u2019"}  # opening → closing: "…", '…', “…”, ‘…’
LINE_SEPARATORS = ("\u2028", "\u2029", "\x0b", "\x0c", "\r", "\x85")   # never inside a line (only \n ends one)

# `open` takes a known folder by its name, never a path: the backend resolves the name to the folder on its desktop
# (C4, C11, C12). A new folder is one entry: its name and the other names models write for it.
FOLDERS: dict[str, tuple[str, ...]] = {
    "home": ("home folder",),
    "desktop": (),
    "documents": (),
    "downloads": (),
    "pictures": ("photos",),
    "music": (),
    "videos": ("movies",),
}
_FOLDER_NAMES = {n: name for name, aliases in FOLDERS.items() for n in (name, *aliases)}


class Bad(ValueError):
    """A line that is not a valid command; the message says what was expected."""


# ----------------------------------------------------------------------------------------- points and rectangles
def _number(v: Any, what: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise Bad(f"{what} must be a number, got {v!r}")
    return v


@dataclass(frozen=True)
class Point:
    """A position as the model wrote it, in convention `coords` (a name in `vision_coords.CONVENTIONS`)."""
    x: float
    y: float
    coords: str

    def __post_init__(self) -> None:
        _number(self.x, "x")
        _number(self.y, "y")
        vision_coords.convention(self.coords)

    def text(self) -> str:
        return f"{_fmt(self.x)} {_fmt(self.y)}"


@dataclass(frozen=True)
class Rect:
    """A rectangle of the screenshot (top left X Y, size W H), in convention `coords`."""
    x: float
    y: float
    w: float
    h: float
    coords: str

    def __post_init__(self) -> None:
        for name in ("x", "y", "w", "h"):
            _number(getattr(self, name), name)
        vision_coords.convention(self.coords)

    def text(self) -> str:
        return " ".join(_fmt(v) for v in (self.x, self.y, self.w, self.h))


@dataclass(frozen=True)
class Described:
    """A target described in words where a position goes (`click "the blue Save button"`, V2 C8): found just before
    its line runs, first in the element table, else by the vision role (`scout/computer/target.py`), and replaced by
    a point; the line is then judged on the screen as it is at that moment, like any other."""
    description: str

    def text(self) -> str:
        return quote(self.description)


def _fmt(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:g}"


def quote(text: str) -> str:
    """Double-quoted, with the escapes the parser reads."""
    s = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    return f'"{s}"'


# ------------------------------------------------------------------------------------------------- the commands
@dataclass(frozen=True, kw_only=True)
class Command:
    """One parsed line. `line` is its line number in the text the model wrote (from 1), `raw` the line as cleaned
    (for a command that types text, its `shown()` form: typed text is never kept outside the command's field)."""
    verb: ClassVar[str] = ""
    hides_text: ClassVar[bool] = False          # it types text: its line is recorded and shown as `shown()` only
    line: int = field(default=0, compare=False)
    raw: str = field(default="", compare=False)

    @property
    def submits(self) -> bool:
        """Submit-like (a line break typed, Enter pressed): C3 treats it as sending or submitting."""
        return False

    @property
    def acts(self) -> bool:
        """It changes something on the screen (posts input, acts on an element, opens something)."""
        return True

    def text(self) -> str:
        """The canonical line."""
        return self.verb

    def shown(self) -> str:
        """The line as it may be recorded or shown (a result, a dry run, a log): typed text only by its length."""
        return self.text()

    @property
    def described(self) -> "Described | None":
        """The described target this line must have found before it runs (C8), if it has one."""
        at = getattr(self, "at", None)
        return at if isinstance(at, Described) else None


@dataclass(frozen=True, kw_only=True)
class Move(Command):
    verb: ClassVar[str] = "move"
    at: "Point | Described"

    def text(self) -> str:
        return f"move {self.at.text()}"


@dataclass(frozen=True, kw_only=True)
class Click(Command):
    verb: ClassVar[str] = "click"
    at: "Point | Described"
    button: str = "left"
    count: int = 1

    def text(self) -> str:
        return f"click {self.at.text()} {self.button}" + (f" x{self.count}" if self.count > 1 else "")


@dataclass(frozen=True, kw_only=True)
class Double(Command):
    verb: ClassVar[str] = "double"
    at: "Point | Described"

    def text(self) -> str:
        return f"double {self.at.text()}"


@dataclass(frozen=True, kw_only=True)
class Drag(Command):
    verb: ClassVar[str] = "drag"
    start: Point
    end: Point

    def text(self) -> str:
        return f"drag {self.start.text()} {self.end.text()}"


@dataclass(frozen=True, kw_only=True)
class Scroll(Command):
    verb: ClassVar[str] = "scroll"
    at: "Point | Described"
    dx: int
    dy: int

    def text(self) -> str:
        return f"scroll {self.at.text()} {self.dx} {self.dy}"


@dataclass(frozen=True, kw_only=True)
class Type(Command):
    verb: ClassVar[str] = "type"
    hides_text: ClassVar[bool] = True
    typed: str = field(repr=False)

    @property
    def submits(self) -> bool:
        return "\n" in self.typed

    def text(self) -> str:
        return f"type {quote(self.typed)}"

    def shown(self) -> str:
        return f"type ({len(self.typed)} chars)"


@dataclass(frozen=True, kw_only=True)
class Press(Command):
    verb: ClassVar[str] = "press"
    keys: tuple[str, ...]                       # platform-neutral key names, in press order

    @property
    def submits(self) -> bool:
        return any(keytable.lookup(k).submits for k in self.keys)

    def text(self) -> str:
        return f"press {'+'.join(self.keys)}"


@dataclass(frozen=True, kw_only=True)
class Hold(Command):
    verb: ClassVar[str] = "hold"
    key: str

    @property
    def submits(self) -> bool:
        return keytable.lookup(self.key).submits

    def text(self) -> str:
        return f"hold {self.key}"


@dataclass(frozen=True, kw_only=True)
class Release(Command):
    verb: ClassVar[str] = "release"
    key: str                                    # a key name, or "all": let go of everything held

    def text(self) -> str:
        return f"release {self.key}"


@dataclass(frozen=True, kw_only=True)
class HoldMouse(Command):
    verb: ClassVar[str] = "hold mouse"
    button: str = "left"

    def text(self) -> str:
        return f"hold mouse {self.button}"


@dataclass(frozen=True, kw_only=True)
class ReleaseMouse(Command):
    verb: ClassVar[str] = "release mouse"
    button: str = "left"

    def text(self) -> str:
        return f"release mouse {self.button}"


@dataclass(frozen=True, kw_only=True)
class Wait(Command):
    verb: ClassVar[str] = "wait"
    ms: int

    def text(self) -> str:
        return f"wait {self.ms}"


@dataclass(frozen=True, kw_only=True)
class Inspect(Command):
    verb: ClassVar[str] = "inspect"
    rect: Rect

    @property
    def acts(self) -> bool:
        return False

    def text(self) -> str:
        return f"inspect {self.rect.text()}"


@dataclass(frozen=True, kw_only=True)
class Open(Command):
    verb: ClassVar[str] = "open"
    target: str                                 # an http(s) URL, an app name, or a key of FOLDERS
    kind: str = "app"                           # one of OPEN_KINDS: "url", "app", "folder"

    @property
    def url(self) -> bool:
        return self.kind == "url"

    def text(self) -> str:
        return f"open {quote(self.target)}"


@dataclass(frozen=True, kw_only=True)
class Copy(Command):
    verb: ClassVar[str] = "copy"
    rect: Rect

    def text(self) -> str:
        return f"copy {self.rect.text()}"


@dataclass(frozen=True, kw_only=True)
class PointAt(Command):
    """`point "…"`: a described target, located by the vision role (C8) before one mouse step."""
    verb: ClassVar[str] = "point"
    description: str

    @property
    def acts(self) -> bool:
        return False

    def text(self) -> str:
        return f"point {quote(self.description)}"


@dataclass(frozen=True, kw_only=True)
class Done(Command):
    verb: ClassVar[str] = "done"
    summary: str = ""

    @property
    def acts(self) -> bool:
        return False

    def text(self) -> str:
        return "done" + (f" {quote(self.summary)}" if self.summary else "")


@dataclass(frozen=True, kw_only=True)
class Note(Command):
    verb: ClassVar[str] = "note"
    note: str

    @property
    def acts(self) -> bool:
        return False

    def text(self) -> str:
        return f"note {quote(self.note)}"


@dataclass(frozen=True, kw_only=True)
class ElementCommand(Command):
    """A command on element `element_id` of the table the model was shown; `element` is that table's entry, kept
    so the executor can check the element has not changed since (C2)."""
    element_id: int
    element: Any = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, kw_only=True)
class ElementPress(ElementCommand):
    verb: ClassVar[str] = "press #N"

    def text(self) -> str:
        return f"press #{self.element_id}"


@dataclass(frozen=True, kw_only=True)
class ElementType(ElementCommand):
    verb: ClassVar[str] = "type #N"
    hides_text: ClassVar[bool] = True
    typed: str = field(repr=False)

    @property
    def submits(self) -> bool:
        return "\n" in self.typed

    def text(self) -> str:
        return f"type #{self.element_id} {quote(self.typed)}"

    def shown(self) -> str:
        return f"type #{self.element_id} ({len(self.typed)} chars)"


@dataclass(frozen=True, kw_only=True)
class ElementFocus(ElementCommand):
    verb: ClassVar[str] = "focus #N"

    def text(self) -> str:
        return f"focus #{self.element_id}"


# ---------------------------------------------------------------------------------------------- parsing helpers
@dataclass(frozen=True)
class Context:
    """What a line is checked against: the coordinate convention the model was asked in, the screenshot's size,
    and the element table it was shown this turn (id → element; None when there was none)."""
    coords: str
    size: tuple[int, int]
    elements: Mapping[int, Any] | None
    word: str = ""                              # the verb as written (`rightclick` makes a right click)

    @property
    def convention(self) -> vision_coords.Convention:
        return vision_coords.convention(self.coords)


_NUM = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")       # ASCII digits only: never another script's digits
_TOKEN_SPLIT = re.compile(r"[\s,]+")


def _tokens(rest: str) -> list[str]:
    return [t for t in _TOKEN_SPLIT.split(rest.strip()) if t]


def _num(token: str, what: str) -> float:
    if not _NUM.fullmatch(token):
        raise Bad(f"{what} must be a number, got {token!r}")
    v = float(token)
    return int(v) if v.is_integer() else v


def _numbers(rest: str, n: int, syntax: str) -> list[float]:
    toks = _tokens(rest)
    if len(toks) != n:
        raise Bad(f"expected {n} numbers: {syntax}")
    return [_num(t, "every value") for t in toks]


def _point(x: float, y: float, ctx: Context) -> Point:
    w, h = ctx.size
    if not ctx.convention.in_range(x, y, w, h):
        raise Bad(f"({_fmt(x)}, {_fmt(y)}) is off the screenshot: positions are on {ctx.convention.range_text(w, h)}")
    return Point(x, y, ctx.coords)


def _rect(v: list[float], ctx: Context, minimum: float | None) -> Rect:
    """X Y on the screenshot and W H at least `minimum` (None: positive)."""
    x, y, w, h = v
    _point(x, y, ctx)
    if minimum is None and (w <= 0 or h <= 0):
        raise Bad("W and H must be positive")
    if minimum is not None and (w < minimum or h < minimum):
        raise Bad(f"W and H must be at least {_fmt(minimum)}")
    return Rect(x, y, w, h, ctx.coords)


def _quoted(rest: str, what: str) -> str:
    """One quoted string and nothing after it; escapes read; raw control characters refused.

    The outer quotes are "…" or '…', or matching smart quotes (“…”, ‘…’); the characters inside are kept as they
    are (a curly quote or apostrophe in the text stays one)."""
    s = rest.strip()
    if s.startswith(":"):
        s = s[1:].strip()
    if not s or s[0] not in QUOTES:
        raise Bad(f"{what} must be in quotes")
    q, out, i = QUOTES[s[0]], [], 1
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s):
            nxt = s[i + 1]
            if not nxt.isprintable():
                raise Bad(f"a control character in the {what}; write a line break as \\n and a tab as \\t")
            out.append(ESCAPES.get(nxt, "\\" + nxt))
            i += 2
            continue
        if ch == q:
            if s[i + 1:].strip():
                raise Bad(f"text after the closing quote of the {what}")
            break
        if not ch.isprintable():
            raise Bad(f"a control character in the {what}; write a line break as \\n and a tab as \\t")
        out.append(ch)
        i += 1
    else:
        raise Bad(f"the {what} has no closing quote")
    return "".join(out)


def _short(text: str, what: str, limit: int, *, empty_ok: bool = False) -> str:
    if not text.strip() and not empty_ok:
        raise Bad(f"the {what} is empty")
    if len(text) > limit:
        raise Bad(f"the {what} is longer than {limit} characters")
    if not text.isprintable():
        raise Bad(f"the {what} must be one line (no \\n or \\t)")
    return text


def _element(rest: str, ctx: Context, *, enabled: bool) -> tuple[int, Any, str]:
    m = re.match(r"#([0-9]{1,6})(?![0-9])(.*)$", rest.strip(), re.S)
    if not m:
        raise Bad("expected #N, an element id from the table")
    n, tail = int(m.group(1)), m.group(2)
    if not 1 <= n <= MAX_ELEMENT_ID:
        raise Bad(f"no element #{n} in the table")
    if ctx.elements is None:
        raise Bad("there is no element table this turn; use coordinates")
    el = ctx.elements.get(n)
    if el is None:
        raise Bad(f"no element #{n} in the table; read the table again")
    if enabled and getattr(el, "enabled", True) is False:
        raise Bad(f"element #{n} is disabled")
    return n, el, tail


def _no_more(tail: str, form: str) -> None:
    if tail.strip():
        raise Bad(f"{form} takes nothing after #N")


# ------------------------------------------------------------------------------------------------ verb parsers
def _starts_quoted(rest: str) -> bool:
    s = rest.strip()
    return bool(s) and s[0] in QUOTES


def _described(rest: str) -> tuple[Described, str]:
    """A quoted description at the start of `rest` (a position's place) and what follows it."""
    s = rest.strip()
    q, i = QUOTES[s[0]], 1
    while i < len(s):
        if s[i] == "\\" and i + 1 < len(s):
            i += 2
            continue
        if s[i] == q:
            break
        i += 1
    else:
        raise Bad("the description has no closing quote")
    text = _short(_quoted(s[:i + 1], "description"), "description", MAX_POINT_CHARS).strip()
    return Described(text), s[i + 1:]


def _position(rest: str, ctx: Context, syntax: str, more: int = 0) -> tuple["Point | Described", list[str]]:
    """X Y, or a quoted description (C8), then `more` numbers or any options (more < 0) after it."""
    if _starts_quoted(rest):
        at, tail = _described(rest)
        toks = _tokens(tail)
        if more >= 0 and len(toks) != more:
            raise Bad(f"expected {more} numbers after the description: {syntax}")
        return at, toks
    if more >= 0:
        v = _numbers(rest, 2 + more, syntax)
        return _point(v[0], v[1], ctx), [str(x) for x in v[2:]]
    toks = _tokens(rest)
    if len(toks) < 2:
        raise Bad(f"expected X Y or a description in quotes: {syntax}")
    return _point(_num(toks[0], "X"), _num(toks[1], "Y"), ctx), toks[2:]


def _p_move(rest: str, ctx: Context) -> dict:
    return {"at": _position(rest, ctx, "move X Y")[0]}


def _p_double(rest: str, ctx: Context) -> dict:
    return {"at": _position(rest, ctx, "double X Y")[0]}


def _p_click(rest: str, ctx: Context) -> dict:
    at, toks = _position(rest, ctx, "X Y", -1)
    toks = ["", "", *toks]
    implied = "right" if ctx.word in ("rightclick", "right_click") else None
    button, count = None, None
    for t in toks[2:]:
        tl = t.lower()
        if tl in BUTTONS:
            if button is not None:
                raise Bad("a click names one button")
            if implied is not None and tl != implied:
                raise Bad(f"{ctx.word} is a {implied} click; it takes no other button")
            button = tl
        elif re.fullmatch(r"x[0-9]+", tl):
            if count is not None:
                raise Bad("a click has one count")
            count = int(tl[1:])
            if not 1 <= count <= MAX_CLICKS:
                raise Bad(f"a click count is x1 to x{MAX_CLICKS}")
        else:
            raise Bad(f"unknown click option {t!r}; options are {', '.join(BUTTONS)} and x1 to x{MAX_CLICKS}")
    return {"at": at, "button": button or implied or "left", "count": count or 1}


def _p_drag(rest: str, ctx: Context) -> dict:
    x1, y1, x2, y2 = _numbers(rest, 4, "drag X1 Y1 X2 Y2")
    return {"start": _point(x1, y1, ctx), "end": _point(x2, y2, ctx)}


def _p_scroll(rest: str, ctx: Context) -> dict:
    at, toks = _position(rest, ctx, "scroll X Y DX DY", 2)
    dx, dy = (_num(t, "every value") for t in toks)
    for d in (dx, dy):
        if abs(d) > MAX_SCROLL:
            raise Bad(f"DX and DY are screenshot pixels up to {MAX_SCROLL}")
    return {"at": at, "dx": round(dx), "dy": round(dy)}


def _p_type(rest: str, ctx: Context) -> dict:
    text = _quoted(rest, "text")
    if not text:
        raise Bad("the text is empty")
    if len(text) > MAX_TYPE_CHARS:
        raise Bad(f"the text is longer than {MAX_TYPE_CHARS} characters")
    return {"typed": text}


def _key_error(e: keytable.KeyNameError) -> Bad:
    return Bad(str(e))


def _p_press(rest: str, ctx: Context) -> dict:
    if not rest.strip():
        raise Bad("expected a key or a chord")
    try:
        return {"keys": tuple(k.name for k in keytable.parse_chord(rest))}
    except keytable.KeyNameError as e:
        raise _key_error(e) from None


def _one_key(rest: str) -> str:
    toks = rest.split()                 # whitespace only: `hold ,` holds the comma key
    if len(toks) != 1 or ("+" in toks[0] and toks[0] != "+"):
        raise Bad("expected one key (hold and release take one key a line)")
    try:
        return keytable.lookup(toks[0]).name
    except keytable.KeyNameError as e:
        raise _key_error(e) from None


def _p_hold(rest: str, ctx: Context) -> dict:
    return {"key": _one_key(rest)}


def _p_release(rest: str, ctx: Context) -> dict:
    if rest.strip().lower() == "all":
        return {"key": "all"}
    return {"key": _one_key(rest)}


def _button(rest: str) -> str:
    toks = _tokens(rest)
    if not toks:
        return "left"
    if len(toks) != 1 or toks[0].lower() not in BUTTONS:
        raise Bad(f"the mouse button is one of {', '.join(BUTTONS)}")
    return toks[0].lower()


def _p_hold_mouse(rest: str, ctx: Context) -> dict:
    return {"button": _button(rest)}


def _p_release_mouse(rest: str, ctx: Context) -> dict:
    return {"button": _button(rest)}


_WAIT = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(ms|s)?", re.I | re.A)     # ASCII: no ſ for s, no odd spaces


def _p_wait(rest: str, ctx: Context) -> dict:
    m = _WAIT.fullmatch(rest.strip())
    if not m:
        raise Bad("expected milliseconds (wait 500), or seconds with s (wait 2s)")
    v = float(m.group(1)) * (1000 if (m.group(2) or "").lower() == "s" else 1)
    if v > MAX_WAIT_MS:
        raise Bad(f"a wait is at most {MAX_WAIT_MS} ms ({MAX_WAIT_MS // 1000} s)")
    return {"ms": round(v)}


def _p_inspect(rest: str, ctx: Context) -> dict:
    return {"rect": _rect(_numbers(rest, 4, "inspect X Y W H"), ctx, None)}


def _p_copy(rest: str, ctx: Context) -> dict:
    return {"rect": _rect(_numbers(rest, 4, "copy X Y W H"), ctx, MIN_COPY)}


OPEN_KINDS = ("url", "app", "folder")
_SCHEME = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*:")
_URL_BAD = re.compile(r'[\s\\"<>]|%(?![0-9a-fA-F]{2})')


def url_problem(target: str) -> str | None:
    """None for a plain http(s) link; else why `open` refuses it. Freefall's `open_links.link_error` rules (no space,
    backslash, double quote, < or >; every % a valid escape; printable once unquoted; a host; no user name, no % in
    the host, no port 0, no colon without a port), and Scout's own `sitematch.host_of`."""
    scheme = _SCHEME.match(target)
    if not scheme:
        return "a link starts with http:// or https://"
    if scheme.group(0)[:-1].lower() not in OPEN_SCHEMES:
        return (f"open takes an http or https link, an app name or a known folder, not a {scheme.group(0)} link")
    if _URL_BAD.search(target) or not unquote(target).isprintable():
        return ("the link is not a plain http(s) address (no spaces, backslashes, quotes, < or >; encode a space as "
                "%20)")
    try:
        url = urlsplit(target)
        port = url.port
    except ValueError:
        return "the link's address does not parse (check its host and port)"
    if (not url.hostname or "@" in url.netloc or "%" in url.netloc or port == 0 or url.netloc.endswith(":")
            or host_of(target) is None):
        return "the link needs a plain host (no user name, no empty or zero port)"
    return None


def folder_for(target: str) -> str | None:
    """The FOLDERS key a target names (any case), or None."""
    return _FOLDER_NAMES.get(" ".join(target.split()).lower())


def app_problem(target: str) -> str | None:
    """None for an app name: letters, digits, spaces, dots, hyphens and underscores, not starting with a hyphen or a
    dot, no word starting with a hyphen, no `..`; anything else (a path, a flag, a UNC path, a drive) is refused
    with the reason; so is an empty name, or one with spaces around it."""
    if not target.strip():
        return "an app name is not empty"
    if target != target.strip():
        return "an app name has no spaces before or after it"
    if any(ch in "/\\" for ch in target):
        return "open takes an app name or a known folder by name, never a path (no / or \\)"
    if ":" in target:
        return "open takes an app name, a known folder or an http(s) link; a name has no colon"
    if any(word.startswith("-") for word in target.split()):
        return "an app name never starts a word with a hyphen (no options)"
    if target.startswith(".") or ".." in target:
        return "an app name never starts with a dot or holds .."
    bad = next((ch for ch in target if not (ch.isalpha() or ch in "0123456789 ._-")), None)
    if bad is not None:
        return (f"an app name holds only letters, digits, spaces, dots, hyphens and underscores, not {bad!r}; "
                f"known folders are {', '.join(FOLDERS)}")
    return None


def open_target(target: str) -> tuple[str, str]:
    """(kind, target) for `open`: an http(s) link as written, a known folder by its FOLDERS key, or an app name;
    Bad with the reason for anything else."""
    if _SCHEME.match(target):                   # an app name has no colon: anything with a scheme is a link
        problem = url_problem(target)
        if problem:
            raise Bad(problem)
        return "url", target
    folder = folder_for(target)
    if folder is not None:
        return "folder", folder
    problem = app_problem(target)
    if problem:
        raise Bad(problem)
    return "app", target


def _p_open(rest: str, ctx: Context) -> dict:
    target = _short(_quoted(rest, "app, folder or link"), "app, folder or link", MAX_OPEN_CHARS).strip()
    kind, target = open_target(target)
    return {"target": target, "kind": kind}


def _p_point(rest: str, ctx: Context) -> dict:
    return {"description": _short(_quoted(rest, "description"), "description", MAX_POINT_CHARS).strip()}


def _p_done(rest: str, ctx: Context) -> dict:
    if not rest.strip():
        return {}
    return {"summary": _short(_quoted(rest, "summary"), "summary", MAX_NOTE_CHARS, empty_ok=True).strip()}


def _p_note(rest: str, ctx: Context) -> dict:
    return {"note": _short(_quoted(rest, "note"), "note", MAX_NOTE_CHARS).strip()}


def _p_el_press(rest: str, ctx: Context) -> dict:
    n, el, tail = _element(rest, ctx, enabled=True)
    _no_more(tail, "press #N")
    return {"element_id": n, "element": el}


def _p_el_focus(rest: str, ctx: Context) -> dict:
    n, el, tail = _element(rest, ctx, enabled=False)
    _no_more(tail, "focus #N")
    return {"element_id": n, "element": el}


def _p_el_type(rest: str, ctx: Context) -> dict:
    n, el, tail = _element(rest, ctx, enabled=True)
    return {"element_id": n, "element": el, **_p_type(tail, ctx)}


# ------------------------------------------------------------------------------------------------- the verb table
def _starts_with_id(rest: str) -> bool:
    return rest.lstrip().startswith("#")


def _always(rest: str) -> bool:
    return True


@dataclass(frozen=True)
class Verb:
    name: str                                       # one or two words, as written (lower case)
    syntax: str                                     # what is expected, quoted in refusals
    parse: Callable[[str, Context], dict]           # the arguments → the command's fields; raises Bad
    produces: type[Command]
    aliases: tuple[str, ...] = ()                   # other first words models write for it
    when: Callable[[str], bool] = _always           # the form applies to these arguments


VERBS: tuple[Verb, ...] = (
    # element forms first: they apply when the arguments start with #N
    Verb("press", "press #N", _p_el_press, ElementPress, ("click",), _starts_with_id),
    Verb("type", 'type #N "text"', _p_el_type, ElementType, ("write",), _starts_with_id),
    Verb("focus", "focus #N", _p_el_focus, ElementFocus),
    # two-word verbs before their one-word heads
    Verb("hold mouse", "hold mouse [left|right|middle]", _p_hold_mouse, HoldMouse),
    Verb("release mouse", "release mouse [left|right|middle]", _p_release_mouse, ReleaseMouse),
    Verb("move", 'move X Y | move "a description"', _p_move, Move, ("hover", "mouse_move")),
    Verb("click", 'click X Y [left|right|middle] [x1|x2|x3] | click "a description" [options]', _p_click, Click,
         ("rightclick", "right_click")),
    Verb("double", 'double X Y | double "a description"', _p_double, Double, ("doubleclick", "double_click",
                                                                               "dblclick")),
    Verb("drag", "drag X1 Y1 X2 Y2", _p_drag, Drag),
    Verb("scroll", 'scroll X Y DX DY | scroll "a description" DX DY', _p_scroll, Scroll),
    Verb("type", 'type "text"', _p_type, Type, ("write",)),
    Verb("press", "press KEY or press ctrl+shift+t", _p_press, Press, ("key", "hotkey", "keypress")),
    Verb("hold", "hold KEY", _p_hold, Hold),
    Verb("release", "release KEY or release all", _p_release, Release),
    Verb("wait", "wait MS (at most 10000) or wait 2s", _p_wait, Wait, ("sleep",)),
    Verb("inspect", "inspect X Y W H", _p_inspect, Inspect),
    Verb("open", f'open "an http(s) link, an app name, or a folder ({", ".join(FOLDERS)})"', _p_open, Open),
    Verb("copy", "copy X Y W H", _p_copy, Copy),
    Verb("point", 'point "a short description of the target"', _p_point, PointAt),
    Verb("done", 'done "summary"', _p_done, Done, ("finish",)),
    Verb("note", 'note "text"', _p_note, Note),
)

# ---------------------------------------------------------------------------------------------------- the parser
_PREFIX = re.compile(r"^(?:[-*•>]+\s*|[0-9]+[.)]\s+)?")
_TICKS = re.compile(r"`+")
_CALL = re.compile(r"^([A-Za-z_]+)\((.*)\)\s*;?$")
_WORD = re.compile(r"[A-Za-z_]+")


def clean(line: str) -> str:
    """The line without the model's habits: a bullet or a number, backticks around the line, `verb(a, b)`.

    Trailing backticks are removed only as the closing half of leading ones, so `press` followed by a backtick
    presses the backtick key.
    Quotes are left as written: smart quotes are read as outer quotes by the string parser, and kept inside a
    string."""
    s = _PREFIX.sub("", line.strip(), count=1).strip()
    ticks = _TICKS.match(s)
    if ticks:
        s = s[ticks.end():].rstrip()
        n = min(len(ticks.group(0)), len(s) - len(s.rstrip("`")))
        s = (s[:-n] if n else s).strip()
    return _CALL.sub(r"\1 \2", s)


def line_problem(line: str) -> str | None:
    """Why a line (without its trailing \\r) cannot be read at all: a non-printable character or a separator
    (U+2028, U+2029, a vertical tab, a form feed, a raw \\r) anywhere in it. Only \\n ends a line, so nothing
    else may split one or hide part of it; a tab between words is the one exception."""
    for ch in line:
        if ch in LINE_SEPARATORS or (ch != "\t" and not ch.isprintable()):
            name = unicodedata.name(ch, f"U+{ord(ch):04X}")
            return (f"the line holds a control character or separator ({name}); write one command per line, and "
                    "a line break in typed text as \\n")
    return None


def _skipped(stripped: str) -> bool:
    return (not stripped or stripped.startswith("```") or stripped.startswith("//")
            or stripped == "#" or stripped.startswith("# "))


_FIRST = re.compile(r"([A-Za-z_]+)(?=$|[\s(#\"'“‘:])(.*)$", re.S)
_SECOND = re.compile(r"\s+([A-Za-z_]+)(?=$|\s)(.*)$", re.S)


def _match(s: str) -> tuple[Verb, str, str] | None:
    """The first table entry that this line is, with its arguments and the verb word as written."""
    m = _FIRST.match(s)
    if not m:
        return None
    first, rest = m.group(1).lower(), m.group(2)
    m2 = _SECOND.match(rest)
    for v in VERBS:
        parts = v.name.split()
        if first not in (parts[0], *v.aliases):
            continue
        if len(parts) == 2:
            if not m2 or m2.group(1).lower() != parts[1]:
                continue
            args = m2.group(2)
        else:
            args = rest
        if v.when(args):
            return v, args, first
    return None


def _all_verbs() -> list[str]:
    seen: list[str] = []
    for v in VERBS:
        if v.syntax.split(" ")[0] not in seen:
            seen.append(v.syntax.split(" ")[0])
    return seen


_QUOTES = "\"'“‘”’"
_QUOTED_PART = re.compile(f"([{_QUOTES}]).*", re.S)


def shown_line(s: str) -> str:
    """A cleaned line as it may be recorded or shown when it did not parse: a `type` line's text hidden, and for a
    line no verb matches, everything from its first quote on (it may be text the model meant to type)."""
    found = _match(s)
    if found is not None:
        verb, args, word = found
        if verb.produces.hides_text:
            n = re.match(r"\s*(#[0-9]{1,6})(?![0-9])", args)
            return f"{word}{' ' + n.group(1) if n else ''} (text hidden)"
        return s
    return _QUOTED_PART.sub(r"\1… (hidden)", s, count=1)


@dataclass(frozen=True)
class Refusal:
    line: int                                   # line number in the text the model wrote (from 1)
    raw: str                                    # the line as `shown_line` gives it: never typed text
    reason: str
    kind: str = "malformed"                     # "malformed": nothing in the turn runs; "limit": past MAX_LINES

    def text(self) -> str:
        return f"line {self.line} ({self.raw!r}): {self.reason}"


@dataclass
class Turn:
    commands: list[Command]
    refused: list[Refusal]

    @property
    def ok(self) -> bool:
        return not self.refused

    @property
    def runnable(self) -> list[Command]:
        """What may run: nothing when a line was malformed; else the commands (the lines past the limit are
        refused, the first MAX_LINES run)."""
        if any(r.kind == "malformed" for r in self.refused):
            return []
        return list(self.commands)

    def reasons(self) -> list[str]:
        return [r.text() for r in self.refused]


def parse_line(line: str, ctx: Context, *, number: int = 1) -> Command:
    """One cleaned or raw line → a command; Bad with the reason (naming what was expected) otherwise. The command's
    `raw` is its `shown()` form for a command that types text, else the cleaned line."""
    problem = line_problem(line.removesuffix("\r"))
    if problem:
        raise Bad(problem)
    s = clean(line)
    found = _match(s)
    if found is None:
        shown = shown_line(s)                    # the word comes from the line as shown: never quoted text
        first = _WORD.match(shown)
        word = first.group(0).lower() if first else re.split(f"[\\s{_QUOTES}]", shown, maxsplit=1)[0]
        if not word:
            raise Bad(f"expected a verb before quoted text; a line is one of: {', '.join(_all_verbs())}")
        heads = [h for v in VERBS for h in (v.name.split()[0], *v.aliases)]
        near = difflib.get_close_matches(word, heads, n=2, cutoff=0.6)
        hint = f" (did you mean {' or '.join(dict.fromkeys(near))}?)" if near else ""
        raise Bad(f"unknown verb {word!r}{hint}; a line is one of: {', '.join(_all_verbs())}")
    verb, args, word = found
    try:
        fields = verb.parse(args, Context(ctx.coords, ctx.size, ctx.elements, word))
    except Bad as e:
        raise Bad(f"{e}; expected: {verb.syntax}") from None
    cmd = verb.produces(line=number, raw=s, **fields)
    return dataclasses.replace(cmd, raw=cmd.shown()) if cmd.hides_text else cmd


def parse(text: str, *, coords: str = vision_coords.DEFAULT, size: tuple[int, int] | None = None,
          elements: Mapping[int, Any] | None = None) -> Turn:
    """A turn's text → its commands and refusals.

    `coords`: the convention the model was asked to write positions in; `size`: the screenshot's size in pixels
    (needed for `pixels`, whose range is the screenshot); `elements`: the element table shown this turn."""
    conv = vision_coords.convention(coords)
    if size is None:
        if conv.name == "pixels":
            raise ValueError("pixel coordinates need the screenshot's size (size=(width, height))")
        size = (0, 0)
    w, h = size
    if isinstance(w, bool) or isinstance(h, bool) or not (isinstance(w, int) and isinstance(h, int)) \
            or (conv.name == "pixels" and (w <= 0 or h <= 0)):
        raise ValueError(f"the screenshot's size must be two positive integers, got {size!r}")
    ctx = Context(conv.name, (w, h), elements)
    commands: list[Command] = []
    refused: list[Refusal] = []
    counted = 0
    for number, line in enumerate(text.split("\n"), 1):        # only \n ends a line: any other separator
        line = line.removesuffix("\r")                            # inside a line is a control character
        stripped = line.strip()
        if _skipped(stripped) and line_problem(line) is None:
            continue
        counted += 1
        if counted > MAX_LINES:
            refused.append(Refusal(number, shown_line(clean(line)), f"more than {MAX_LINES} lines in one turn; this "
                                   "line and the ones after it did not run: write them next turn", kind="limit"))
            continue
        try:
            commands.append(parse_line(line, ctx, number=number))
        except Bad as e:
            refused.append(Refusal(number, shown_line(clean(line)), str(e)))
    return Turn(commands, refused)
