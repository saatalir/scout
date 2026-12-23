"""V2 C11 — a session on a person's own desktop is bound to one app (platform-neutral; C12 reuses it).

Ported in design from Freefall's private mode, `clients/core/src/privacy.rs` and `clients/linux/src/windows.rs`
(https://github.com/walidboulanouar/freefall at 67d3757, MIT licence; see LICENSES/freefall-MIT.txt): one app
instance, pinned by its process id and the process's start time (a pid alone can be reused), and failing closed.

- **Which app** (`BIND_WAYS`, one table; the first way that applies decides): the app the task names (`--app`), or
  the window in front when the desktop opens, confirmed by the person. Never the terminal Scout itself runs in (a
  process Scout descends from), never a process whose start time cannot be read.
- **What a frame may show** (`view`): the app's own windows, each minus every window stacked above it that is not
  the app's (another app's, or one whose owner is unknown): everything else is blacked out (`mask_rgb`). No window
  of the app on the screen: a black frame.
- **When Scout may act** (`STATES`): only while the app is alive (the same pid and start time) and one of its
  windows is in front. Gone, no window, or another app in front: every acting line is refused (the reason and what
  to do), until the app is back in front or the person binds again (desktop_open).
- **Where Scout may act** (`View.allows`): a pointer event only at a point inside what the frame shows of the app.

A new way to choose the app is one `BindWay` in `BIND_WAYS` (AGENTS.md §5, "Add a way to bind a session to an
app"). The OS side gives only facts: the windows bottom to top (`Window`), the one in front, and a `ProcessProbe`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable, Protocol, Sequence

Rect = tuple[int, int, int, int]                 # x, y, width, height in the screen's own pixels


# ----------------------------------------------------------------------------------------------- rectangles
def intersect(a: Rect, b: Rect) -> Rect | None:
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    return (x1, y1, x2 - x1, y2 - y1) if x2 > x1 and y2 > y1 else None


def subtract(r: Rect, cut: Rect) -> list[Rect]:
    """`r` without `cut`: at most four rectangles, none overlapping."""
    hit = intersect(r, cut)
    if hit is None:
        return [r]
    x, y, w, h = r
    hx, hy, hw, hh = hit
    out = []
    if hy > y:
        out.append((x, y, w, hy - y))                                    # above
    if hy + hh < y + h:
        out.append((x, hy + hh, w, y + h - (hy + hh)))                   # below
    if hx > x:
        out.append((x, hy, hx - x, hh))                                  # left
    if hx + hw < x + w:
        out.append((hx + hw, hy, x + w - (hx + hw), hh))                 # right
    return out


def subtract_all(rects: Iterable[Rect], cut: Rect) -> list[Rect]:
    return [piece for r in rects for piece in subtract(r, cut)]


def contains(rects: Iterable[Rect], x: float, y: float) -> bool:
    return any(rx <= x < rx + rw and ry <= y < ry + rh for rx, ry, rw, rh in rects)


def mask_rgb(rgb: bytes, width: int, height: int, keep: Sequence[Rect]) -> bytes:
    """Packed RGB rows with every pixel outside `keep` black (Freefall's private-mode frame)."""
    out = bytearray(width * height * 3)
    stride = width * 3
    for r in keep:
        clipped = intersect(r, (0, 0, width, height))
        if clipped is None:
            continue
        x, y, w, h = clipped
        for row in range(y, y + h):
            a = row * stride + x * 3
            out[a:a + w * 3] = rgb[a:a + w * 3]
    return bytes(out)


# ----------------------------------------------------------------------------------------------- processes
@dataclass(frozen=True)
class ProcessId:
    """One app instance: its pid and the process's start time as the OS gives it (Linux: /proc start ticks)."""
    pid: int
    started: str


class ProcessProbe(Protocol):
    def start_time(self, pid: int) -> str | None: ...


@dataclass(frozen=True)
class Window:
    """A top-level window as the OS lists it (bottom to top): its owner's pid (None: unknown), its rectangle in screen
    pixels, whether it is shown, its app's name (X11: WM_CLASS) and title."""
    id: int
    pid: int | None
    rect: Rect
    viewable: bool = True
    app: str = ""
    title: str = ""
    aliases: tuple[str, ...] = ()                  # other names of its app (X11: WM_CLASS's instance name)


@dataclass(frozen=True)
class Binding:
    app: str                                       # the app's name, as the person sees it
    process: ProcessId
    how: str                                       # the BIND_WAYS entry that made it
    title: str = ""                                # the window's title when it was bound (for the person)

    def describe(self) -> str:
        return f"{self.app} (pid {self.process.pid})"


# ----------------------------------------------------------------------------------------------- what is allowed now
@dataclass(frozen=True)
class State:
    name: str
    acting: bool                                   # acting lines may run
    reason: str                                    # why not, a template over {app}
    fix: str


BOUND, NOT_FRONT, NO_WINDOW, GONE = "bound", "not-front", "no-window", "gone"
STATES: dict[str, State] = {s.name: s for s in (
    State(BOUND, True, "", ""),
    State(NOT_FRONT, False, "{app} is not the app in front: Scout acts only while one of its windows is in front",
          "the person brings {app} to the front (Scout waits until they are idle), or hand_to_human"),
    State(NO_WINDOW, False, "{app} shows no window on the screen (closed or minimised)",
          "the person shows {app}'s window again; or desktop_close and desktop_open to bind another app"),
    State(GONE, False, "{app} has gone (its process ended, or its pid now belongs to another process)",
          "desktop_close, then desktop_open: Scout binds to the app again (the person confirms)"),
)}


@dataclass(frozen=True)
class View:
    """What the binding allows at one moment: what a frame may show (`keep`), the app's windows, whether it is in
    front, and the state with its reason."""
    state: str
    keep: tuple[Rect, ...] = ()
    windows: tuple[Window, ...] = ()
    front: bool = False
    app: str = ""

    @property
    def acting(self) -> bool:
        return STATES[self.state].acting

    @property
    def reason(self) -> str:
        return STATES[self.state].reason.format(app=self.app)

    @property
    def fix(self) -> str:
        return STATES[self.state].fix.format(app=self.app)

    def allows(self, x: float, y: float) -> bool:
        """A pointer event at (x, y) lands on what the frame shows of the app."""
        return self.acting and contains(self.keep, x, y)

    def same(self, other: "View") -> bool:
        return (self.state, self.keep, tuple((w.id, w.rect) for w in self.windows)) == \
            (other.state, other.keep, tuple((w.id, w.rect) for w in other.windows))


def alive(binding: Binding, probe: ProcessProbe) -> bool:
    """The bound process still runs and is the same one (a reused pid has another start time)."""
    try:
        return probe.start_time(binding.process.pid) == binding.process.started
    except Exception:  # noqa: BLE001 - a probe that cannot answer: gone (fail closed)
        return False


def view(binding: Binding, windows: Sequence[Window], front: int | None, probe: ProcessProbe,
         screen: Rect) -> View:
    """The view of `binding` on these windows (bottom to top) and the window in front (its id; None: unknown)."""
    app = binding.app
    if not alive(binding, probe):
        return View(GONE, app=app)
    pid = binding.process.pid
    mine = [i for i, w in enumerate(windows) if w.pid == pid and w.viewable]
    keep: list[Rect] = []
    for i in mine:
        visible = intersect(windows[i].rect, screen)
        pieces = [visible] if visible else []
        for above in windows[i + 1:]:
            if above.viewable and above.pid != pid:          # another app's, or an unknown owner: blacked out
                pieces = subtract_all(pieces, above.rect)
        keep.extend(pieces)
    own = tuple(windows[i] for i in mine)
    if not keep:
        return View(NO_WINDOW, (), own, False, app)
    in_front = front is not None and any(w.id == front for w in own)
    return View(BOUND if in_front else NOT_FRONT, tuple(keep), own, in_front, app)


# ----------------------------------------------------------------------------------------------- choosing the app
@dataclass
class Request:
    """What a bind way decides on: the app the task names (or None), the windows, the one in front, the probe, the
    pids Scout descends from (never bound: the terminal it runs in), and `ask(summary)` for the person."""
    app: str | None
    windows: Sequence[Window]
    front: int | None
    probe: ProcessProbe
    own_pids: frozenset[int] = frozenset()
    ask: Callable[[str], bool] = lambda summary: False
    asked: list[str] = field(default_factory=list)


def app_key(name: str) -> str:
    """Names compared as the person writes them (C9's `notes.app_key`: case, spaces, `.app`/`.exe` ignored)."""
    from ..notes import app_key as key
    return key(name)


def _process(w: Window, r: Request) -> ProcessId | str:
    if w.pid is None:
        return f"the window {w.title[:60]!r} does not say which process owns it"
    if w.pid in r.own_pids:
        return "the window in question is the terminal Scout runs in (Scout never binds to itself)"
    try:
        started = r.probe.start_time(w.pid)
    except Exception:  # noqa: BLE001
        started = None
    if not started:
        return f"the start time of pid {w.pid} cannot be read (a reused pid could not be told apart)"
    return ProcessId(w.pid, started)


def _by_app(r: Request) -> Binding | str:
    want = app_key(r.app or "")
    candidates = [w for w in r.windows if w.viewable and w.pid is not None
                  and any(app_key(n) == want for n in (w.app, *w.aliases) if n)]
    if not candidates:
        return (f"no window of {r.app!r} is on the screen (apps there: "
                f"{', '.join(sorted({w.app for w in r.windows if w.app and w.viewable})[:8]) or 'none'}); start it, "
                "then desktop_open again")
    front = next((w for w in candidates if w.id == r.front), None)
    pids = sorted({w.pid for w in candidates})
    if front is None and len(pids) > 1:
        return (f"{len(pids)} processes of {r.app!r} have windows; the person brings the one to use to the front, "
                "then desktop_open again")
    w = front or candidates[-1]
    p = _process(w, r)
    if isinstance(p, str):
        return p
    return Binding(w.app or r.app or "", p, "app", w.title)


def _by_front(r: Request) -> Binding | str:
    w = next((x for x in r.windows if x.id == r.front), None) if r.front is not None else None
    if w is None:
        return "no window is in front, so there is no app to bind to; run the task with --app <name>"
    p = _process(w, r)
    if isinstance(p, str):
        return p + "; run the task with --app <name>, or bring the app to the front and desktop_open again"
    b = Binding(w.app or "the app in front", p, "front", w.title)
    summary = (f"Scout would work on your own desktop in {b.describe()}, window {w.title[:80]!r}, and only there: it "
               "sees only that app's windows and acts only while one of them is in front. Bind to it?")
    r.asked.append(summary)
    if not r.ask(summary):
        return "the person did not confirm the app in front; run the task with --app <name>, or try again"
    return b


@dataclass(frozen=True)
class BindWay:
    name: str
    meaning: str
    applies: Callable[[Request], bool]
    choose: Callable[[Request], "Binding | str"]       # the binding, or why there is none


BIND_WAYS: tuple[BindWay, ...] = (
    BindWay("app", "the app the task names (--app): its window in front, else its only process with a window",
            lambda r: bool(r.app), _by_app),
    BindWay("front", "the window in front when the desktop opens, confirmed by the person",
            lambda r: not r.app, _by_front),
)


def choose(r: Request) -> Binding | str:
    """The binding for this request by the first way that applies, or why there is none."""
    for way in BIND_WAYS:
        if way.applies(r):
            return way.choose(r)
    return "no way to choose the app applies"
