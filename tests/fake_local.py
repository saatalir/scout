"""V2 C11 test fakes for the local X11 backend (scout/computer/local_x11.py): a person's X session with windows by
owner, an accessibility bus whose apps have pids, a process table, an input source the test pushes events into, and
a clock that moves only when told. Nothing here opens a display, a bus or reads real input.

Scout's own input through the fake screen (motion, buttons, keys: what XTest would post) is pushed to the source
marked `own`, as XInput2 reports XTest's device: the tests check that it never counts as the person's."""

from __future__ import annotations

from typing import Any

from fake_desk import FakeBus, FakeScreen, node
from scout.computer import binding as bnd
from scout.computer import person

EDITOR, CHAT = 100, 200            # the pids of the bound app and of another app
EDITOR_WIN, CHAT_WIN = 11, 22      # their windows' ids
EDITOR_RECT = (0, 0, 800, 600)
CHAT_RECT = (600, 0, 680, 400)     # above the editor's top right corner (600..800 × 0..400 is covered)


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeSource:
    """The person's input as the test pushes it, and Scout's own (pushed by the screen, marked own)."""
    name = "fake"

    def __init__(self, clock: Clock, fail: str | None = None):
        self.clock = clock
        self.fail = fail
        self.push_fn = None
        self.died_fn = None
        self.stopped = False

    def start(self, push, died) -> None:
        if self.fail:
            from scout.computer.local_x11 import LocalError
            raise LocalError(self.fail, "the fix")
        self.push_fn, self.died_fn = push, died

    def stop(self) -> None:
        self.stopped = True

    def person(self, kind: str, *, escape: bool = False) -> str:
        return self.push_fn(person.InputEvent(kind, self.clock(), escape=escape))

    def own(self, kind: str) -> str:
        return self.push_fn(person.InputEvent(kind, self.clock(), own=True)) if self.push_fn else "none"

    def die(self, why: str = "the X connection ended") -> None:
        self.died_fn(why)


class FakeLocalScreen(FakeScreen):
    """FakeScreen with windows by owner (bottom to top), the one in front, the pointer, and XTest's own events."""

    def __init__(self, windows=None, front: int | None = EDITOR_WIN, **kw):
        super().__init__(**kw)
        self.wins = list(windows if windows is not None else default_windows())
        self.front_id = front
        self.source: FakeSource | None = None
        self.snapshots = 0
        self.focus_pid: int | None | str = "front"     # X11's input focus, by the X server: "front" = the front's
        self.changes = 0                               # structure events on the root (a window mapped, moved…)

    def snapshot(self):
        self.snapshots += 1
        return list(self.wins), self.front_id

    def structure_serial(self):
        return self.changes

    def input_focus_pid(self):
        if self.focus_pid == "front":
            return next((w.pid for w in self.wins if w.id == self.front_id), None)
        return self.focus_pid

    def pointer(self):
        return tuple(self.s["pointer"])

    def _own(self, kind: str) -> None:
        if self.source is not None:
            self.source.own(kind)

    def motion(self, x, y):
        super().motion(x, y)
        self._own("move")

    def button(self, n, press):
        super().button(n, press)
        if n in (4, 5, 6, 7):                       # a wheel click: one raw scroll (its release: none)
            if press:
                self._own("scroll")
        else:
            self._own("button_down" if press else "button_up")

    def key(self, sym, press):
        super().key(sym, press)
        self._own("key_down" if press else "key_up")


def default_windows() -> list[bnd.Window]:
    return [bnd.Window(EDITOR_WIN, EDITOR, EDITOR_RECT, True, "Gedit", "notes.txt - gedit", ("gedit",)),
            bnd.Window(CHAT_WIN, CHAT, CHAT_RECT, True, "Chat", "Secret chat with Bob", ("chat",))]


class FakeLocalBus(FakeBus):
    def process_id(self, app: Any) -> int | None:
        return self.tree["nodes"][app].get("pid")


def two_apps() -> dict:
    """The editor (pid 100): New, a name entry, Save (under the chat window), a terminal; the chat app (pid 200):
    its Send button and a message field."""
    t = {
        "ed": {**node("application", "gedit", children=["edframe"], interfaces=()), "pid": EDITOR},
        "edframe": node("frame", "notes.txt - gedit", EDITOR_RECT, children=["new", "name", "save", "term",
                                                                             "noaction"]),
        "new": node("push button", "New", (20, 20, 80, 30), interfaces=("Component", "Action"), actions=["click"]),
        "name": node("entry", "File name", (20, 60, 300, 30), interfaces=("Component", "Text", "EditableText"),
                     text="", extra_states=("single_line", "editable", "focusable")),
        "save": node("push button", "Save", (650, 100, 80, 30), interfaces=("Component", "Action"),
                     actions=["click"]),
        "term": node("terminal", "Terminal", (20, 300, 500, 250), interfaces=("Component",),
                     extra_states=("focused", "focusable")),
        "noaction": node("push button", "Odd", (20, 100, 80, 30), interfaces=("Component",)),
        "chat": {**node("application", "chat", children=["chatframe"], interfaces=()), "pid": CHAT},
        "chatframe": node("frame", "Secret chat with Bob", CHAT_RECT, children=["send", "msg"]),
        "send": node("push button", "Send to Bob", (900, 100, 80, 30), interfaces=("Component", "Action"),
                     actions=["click"]),
        "msg": node("entry", "Message", (700, 300, 300, 30), interfaces=("Component", "Text", "EditableText"),
                    text="hello Bob", extra_states=("single_line", "editable")),
    }
    return {"apps": ["ed", "chat"], "nodes": t}


class FakeProbe:
    def __init__(self, started: dict[int, str] | None = None, parents: dict[int, int] | None = None):
        self.started = dict(started if started is not None else {EDITOR: "5000", CHAT: "6000"})
        self.parents = dict(parents or {})

    def start_time(self, pid: int) -> str | None:
        return self.started.get(pid)

    def parent(self, pid: int) -> int | None:
        return self.parents.get(pid)


def local_backend(*, app: str | None = "gedit", drive: bool = False, windows=None, front=EDITOR_WIN, tree=None,
                  probe: FakeProbe | None = None, ask=None, on_stop=None, own_pids=frozenset(), source_fail=None,
                  clock: Clock | None = None, cls=None, environ=None, run=None):
    """A LocalX11Backend over the fakes, connected. Returns (backend, screen, bus, source, probe, clock)."""
    from scout.computer.local_x11 import LocalX11Backend
    cls = cls or LocalX11Backend
    clock = clock or Clock()
    screen = FakeLocalScreen(windows, front)
    bus = FakeLocalBus(tree or two_apps())
    source = FakeSource(clock, source_fail)
    screen.source = source
    probe = probe or FakeProbe()
    b = cls(app=app, ask=ask, on_stop=on_stop, drive=drive, screen=screen, bus=bus, source=source,
                        probe=probe, own_pids=own_pids, clock=clock, sleep=clock.advance, environ=environ, run=run)
    return b, screen, bus, source, probe, clock
