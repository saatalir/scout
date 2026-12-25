"""V2 C12 test fakes for the macOS backend (scout/computer/local_mac.py): a Mac's windows by owner (in points, on a
Retina display: 2 pixels a point), frames composited from the windows asked for only, an Accessibility API over a
tree of nodes per pid, Quartz input that the fake tap sees tagged as Scout's own, and the three permissions. Nothing
here touches the real Mac: no screen is captured, no event posted, no tap made, no permission read (the PyObjC
frameworks are blocked for the whole run by tests/conftest.py).

The scene: TextEdit (pid 100) with one window, its menu bar (Apple, TextEdit, File); Chat (pid 200) whose window
covers TextEdit's top right; the system's menu bar window and the Dock."""

from __future__ import annotations

from typing import Any

from fake_local import Clock, FakeProbe, FakeSource  # noqa: F401 (re-exported for the tests)
from scout.computer import binding as bnd
from scout.computer import local_mac as lm

EDIT, CHAT, SERVER, DOCK = 100, 200, 50, 60           # pids
EDIT_WIN, CHAT_WIN, MENU_WIN, DOCK_WIN = 11, 22, 99, 98
W_PT, H_PT, SCALE = 640, 400, 2                      # the main display in points, 2 pixels a point
EDIT_RECT = (0, 22, 400, 300)
CHAT_RECT = (300, 22, 340, 200)                       # above TextEdit's top right (300..400 × 22..222 covered)
COLOURS = {EDIT: (200, 180, 40), CHAT: (10, 120, 250), SERVER: (90, 90, 90), DOCK: (60, 200, 60)}


def default_windows() -> list[bnd.Window]:
    """Bottom to top, as the backend's snapshot gives them."""
    return [bnd.Window(EDIT_WIN, EDIT, EDIT_RECT, True, "TextEdit", "Untitled", ("com.apple.TextEdit", "TextEdit")),
            bnd.Window(CHAT_WIN, CHAT, CHAT_RECT, True, "Chat", "Secret chat with Bob", ("com.example.chat",)),
            bnd.Window(DOCK_WIN, DOCK, (100, 380, 440, 20), True, "Dock", "Dock"),
            bnd.Window(MENU_WIN, SERVER, (0, 0, W_PT, 22), True, "Window Server", "Menubar")]


class FakeGrants:
    """The three permissions, as preflight calls would give them; `calls` says which were read."""

    def __init__(self, **missing: bool):
        self.missing = {k.replace("_", "-") for k, v in missing.items() if v}
        self.calls: list[str] = []

    def _ok(self, name: str) -> bool:
        self.calls.append(name)
        return name not in self.missing

    def accessibility(self) -> bool:
        return self._ok("accessibility")

    def screen_recording(self) -> bool:
        return self._ok("screen-recording")

    def input_monitoring(self) -> bool:
        return self._ok("input-monitoring")


class FakeMacScreen:
    """Windows bottom to top (points), the window in front, levels, the system menu bar window; `grab(ids)` paints
    only the windows asked for (each in its owner's colour, in device pixels) onto a transparent frame."""

    def __init__(self, windows=None, front: int | None = EDIT_WIN, levels=None, bundles=None):
        self.wins = list(windows if windows is not None else default_windows())
        self.front_id = front
        self.levels = dict(levels if levels is not None else {MENU_WIN: 24, DOCK_WIN: 20})
        self.menu_bar = MENU_WIN
        self.bundles = dict(bundles or {})
        self.grabbed: list[list[int]] = []
        self.pointer_at = (5.0, 5.0)
        self.on_grab = None

    def size(self):
        return float(W_PT), float(H_PT)

    def pixel_size(self):
        return W_PT * SCALE, H_PT * SCALE

    def snapshot(self):
        return list(self.wins), self.front_id

    def front_pid(self):
        return next((w.pid for w in self.wins if w.id == self.front_id), None)

    def pids_of_bundle(self, bundle: str) -> list[int]:
        return list(self.bundles.get(bundle, []))

    def pointer(self):
        return self.pointer_at

    def grab(self, ids: list[int], pid: int):
        self.grabbed.append(list(ids))
        pw, ph = self.pixel_size()
        buf = bytearray(pw * ph * 4)                       # BGRA, transparent black
        for w in self.wins:                                # bottom to top: what is asked for only
            if w.id not in ids or not w.viewable:
                continue
            r, g, b = COLOURS.get(w.pid, (255, 255, 255))
            x, y, ww, hh = (int(v * SCALE) for v in w.rect)
            px = bytes((b, g, r, 255)) * max(0, min(pw, x + ww) - max(0, x))
            for row in range(max(0, y), min(ph, y + hh)):
                a = (row * pw + max(0, x)) * 4
                buf[a:a + len(px)] = px
        if self.on_grab is not None:
            self.on_grab()
        return bytes(buf), pw, ph, pw * 4, "BGRA"


# ------------------------------------------------------------------------------------------------ accessibility
class Node:
    def __init__(self, nid: str, attrs: dict, children=(), actions=(), settable=()):
        self.id, self.attrs = nid, dict(attrs)
        self.kids = list(children)
        self.actions = list(actions)
        self.settable = set(settable)

    def __repr__(self) -> str:
        return f"Node({self.id})"


def n(nid: str, role: str, title: str = "", rect=None, *, children=(), actions=(), settable=(), **attrs) -> Node:
    a = {"AXRole": role, **({"AXTitle": title} if title else {}), **attrs}
    if rect is not None:
        a["rect"] = rect
    return Node(nid, a, children, actions, settable)


class FakeAX:
    """An Accessibility API over trees of `Node`s by pid; `log` holds what was read and done."""

    def __init__(self, apps: dict[int, Node]):
        self.apps = apps
        self.log: dict[str, list] = {"apps": [], "read": [], "performed": [], "set": []}

    def app(self, pid: int) -> Node:
        self.log["apps"].append(pid)
        return self.apps.get(pid) or Node(f"none-{pid}", {})

    def attr(self, el: Node, name: str) -> Any:
        self.log["read"].append((el.id, name))
        if name == "AXChildren":
            return list(el.kids)
        if name in ("AXFocusedUIElement", "AXFocusedWindow") and name not in el.attrs and \
                el.attrs.get("AXRole") == "AXApplication":
            return self._first(el, (lambda x: x.attrs.get("AXFocused")) if name == "AXFocusedUIElement" else
                               (lambda x: x.attrs.get("AXRole") == "AXWindow"))
        return el.attrs.get(name)

    def _first(self, el: Node, test) -> Node | None:
        for k in el.kids:
            if test(k):
                return k
            found = self._first(k, test)
            if found is not None:
                return found
        return None

    def rect(self, el: Node):
        return el.attrs.get("rect")

    def children(self, el: Node) -> list:
        return list(el.kids)

    def actions(self, el: Node) -> list[str]:
        return list(el.actions)

    def perform(self, el: Node, action: str) -> bool:
        self.log["performed"].append((el.id, action))
        return action in el.actions

    def settable(self, el: Node, name: str) -> bool:
        return name in el.settable

    def set(self, el: Node, name: str, value: Any) -> bool:
        self.log["set"].append((el.id, name, value if name != "AXSelectedText" else len(str(value))))
        if name not in el.settable:
            return False
        if name == "AXSelectedText":
            el.attrs["AXValue"] = str(el.attrs.get("AXValue") or "") + str(value)
        else:
            el.attrs[name] = value
        return True

    def pid(self, el: Node) -> int | None:
        """The pid whose tree holds the element."""
        for pid, top in self.apps.items():
            if top is el or self._first(top, lambda x: x is el) is not None:
                return pid
        return None

    def values_read(self, nid: str) -> list[str]:
        return [a for i, a in self.log["read"] if i == nid and a in ("AXValue", "AXSelectedText")]


SECRET = "s3cret-fixture"


def textedit(file_open: bool = False, terminal: bool = False, focused: bool = True) -> dict[int, Node]:
    """TextEdit (pid 100): a text area, Save, an odd button with no action, a password field (with something under
    it), a file name field labelled by a static text, a disabled button; its menu bar; Chat (pid 200)."""
    label = n("label", "AXStaticText", rect=(20, 130, 80, 20), AXValue="File name")
    menu = n("filemenu", "AXMenu", rect=(110, 22, 150, 60), children=[
        n("menusave", "AXMenuItem", "Save…", (112, 26, 140, 20), actions=["AXPress"], AXEnabled=True)])
    bar = n("bar", "AXMenuBar", rect=(0, 0, W_PT, 22), children=[
        n("apple", "AXMenuBarItem", "Apple", (0, 0, 30, 22), actions=["AXPress"], AXEnabled=True),
        n("appmenu", "AXMenuBarItem", "TextEdit", (40, 0, 60, 22), actions=["AXPress"], AXEnabled=True),
        n("file", "AXMenuBarItem", "File", (110, 0, 40, 22), actions=["AXPress"], AXEnabled=True,
          AXSelected=file_open, children=[menu])])
    win = n("win", "AXWindow", "Untitled", EDIT_RECT, AXSubrole="AXStandardWindow", children=[
        n("text", "AXTextArea", "", (10, 40, 280, 80), settable=("AXSelectedText", "AXFocused", "AXValue"),
          AXValue="draft text", AXEnabled=True, AXFocused=focused or terminal),
        n("save", "AXButton", "Save", (320, 40, 60, 20), actions=["AXPress"], AXEnabled=True),   # under the chat
        n("ok", "AXButton", "OK", (20, 260, 60, 20), actions=["AXPress"], AXEnabled=True),
        n("odd", "AXButton", "Odd", (100, 260, 60, 20), AXEnabled=True),
        n("off", "AXButton", "Disabled", (180, 260, 60, 20), actions=["AXPress"], AXEnabled=False),
        n("pw", "AXTextField", "Password", (20, 200, 200, 20), AXSubrole="AXSecureTextField", AXValue=SECRET,
          AXEnabled=True, settable=("AXValue", "AXFocused", "AXSelectedText"),
          children=[n("under", "AXStaticText", rect=(22, 202, 50, 10), AXValue="under the password")]),
        label,
        n("fname", "AXTextField", "", (110, 130, 150, 20), AXTitleUIElement=label, AXValue="",
          settable=("AXValue", "AXFocused"), AXEnabled=True),
    ])
    edit = n("edit", "AXApplication", "Terminal" if terminal else "TextEdit", children=[win, bar], AXMenuBar=bar)
    chat = n("chat", "AXApplication", "Chat", children=[
        n("chatwin", "AXWindow", "Secret chat with Bob", CHAT_RECT, children=[
            n("send", "AXButton", "Send to Bob", (500, 60, 80, 20), actions=["AXPress"], AXEnabled=True)])])
    return {EDIT: edit, CHAT: chat}


class FakeSecure:
    """Secure Event Input: off unless a test turns it on (None: cannot be read)."""

    def __init__(self, on: bool | None = False):
        self.value = on

    def on(self):
        return self.value


class FakeInput:
    """Quartz input: what was posted (in points, with flags), each seen by the tap as Scout's own (through
    `local_mac.from_quartz` with Scout's tag, as the real tap would)."""

    def __init__(self, source: FakeSource, clock: Clock):
        self.source, self.clock = source, clock
        self.events: list[tuple] = []
        self.pointer_at = (5.0, 5.0)
        self.on_key = None
        self.pids: list = []                        # the process each keyboard event was sent to
        self.scrolled_at: list = []                 # each scroll event's location

    def _tap(self, etype: int, keycode: int | None = None) -> None:
        got = lm.from_quartz(etype, keycode, lm.SCOUT_TAG, self.clock())
        if got is not None and self.source.push_fn is not None:
            self.source.push_fn(got)

    def move(self, x, y, held, flags):
        self.events.append(("move", x, y, held, flags))
        self.pointer_at = (x, y)
        self._tap(lm.EV_LEFT_DRAG if held else lm.EV_MOVED)

    def button(self, button, down, x, y, flags):
        self.events.append(("button", button, down, x, y, flags))
        self._tap(lm.EV_LEFT_DOWN if down else lm.EV_LEFT_UP)

    def key(self, code, down, flags, pid=None):
        self.events.append(("key", code, down, flags))
        self.pids.append(pid)
        self._tap(lm.EV_KEY_DOWN if down else lm.EV_KEY_UP, code)
        if self.on_key is not None and down:
            self.on_key(code)

    def text(self, ch, flags, pid=None):
        self.events.append(("text", len(ch), flags))
        self.pids.append(pid)
        self._tap(lm.EV_KEY_DOWN, 0)
        if self.on_key is not None:
            self.on_key(0)

    def scroll(self, dx, dy, flags, at=None):
        self.events.append(("scroll", dx, dy, flags))
        self.scrolled_at.append(at)
        self._tap(lm.EV_SCROLL)

    def pointer(self):
        return self.pointer_at

    def typed(self) -> int:
        return sum(e[1] for e in self.events if e[0] == "text")


def mac_backend(*, app: str | None = "TextEdit", drive: bool = False, windows=None, front=EDIT_WIN, apps=None,
                probe: FakeProbe | None = None, ask=None, on_stop=None, own_pids=frozenset(), source_fail=None,
                clock: Clock | None = None, grants: FakeGrants | None = None, environ=None, bundles=None, cls=None, run=None, secure=None):
    """A LocalMacBackend over the fakes (not yet connected). Returns (backend, screen, ax, source, probe, clock, input)."""
    cls = cls or lm.LocalMacBackend
    clock = clock or Clock()
    screen = FakeMacScreen(windows, front, bundles=bundles)
    ax = FakeAX(apps or textedit())
    source = FakeSource(clock, source_fail)
    probe = probe or FakeProbe({EDIT: "1798000000.000100", CHAT: "1798000001.000200", SERVER: "1", DOCK: "2"})
    inp = FakeInput(source, clock) if drive else None
    b = cls(app=app, ask=ask, on_stop=on_stop, drive=drive, screen=screen, ax=ax, input=inp, source=source,
            probe=probe, own_pids=own_pids, clock=clock, sleep=clock.advance, grants=grants or FakeGrants(),
            environ=environ if environ is not None else {}, run=run, secure=secure or FakeSecure())
    return b, screen, ax, source, probe, clock, inp
