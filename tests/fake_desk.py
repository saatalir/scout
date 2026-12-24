"""V2 C4 test fakes for deploy/desktop/desk-helper: a fake X11 screen and a scripted accessibility bus, standing in
for the helper's two OS classes (`X11Screen`, `AtspiBus`).

Both can keep their state in a folder (`FakeScreen(folder=…)`, `FakeBus(folder=…)`), so that several helper
processes (a reconnect) share one "X server" and one tree, as they would in the container: `screen.json` (keys and
buttons down, every input event, what was typed, the screen's look), `tree.json` (the accessibility tree; edit it
to change the screen), `bus.json` (every text read, action, focus and insert the helper made). Nothing here reads
a real display or bus.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = ROOT / "deploy" / "desktop" / "desk-helper"


def load_helper():
    """deploy/desktop/desk-helper as a module (it has no .py ending: it is a command in the image)."""
    loader = importlib.machinery.SourceFileLoader("desk_helper", str(HELPER_PATH))
    spec = importlib.util.spec_from_loader("desk_helper", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["desk_helper"] = mod
    loader.exec_module(mod)
    return mod


dh = load_helper()

# A few X11 keysyms by name (the rest: one character is its own code point).
NAMED = {"Control_L": 0xFFE3, "Control_R": 0xFFE4, "Shift_L": 0xFFE1, "Shift_R": 0xFFE2, "Alt_L": 0xFFE9,
         "Super_L": 0xFFEB, "Return": 0xFF0D, "Tab": 0xFF09, "BackSpace": 0xFF08, "Escape": 0xFF1B,
         "Delete": 0xFFFF, "Home": 0xFF50, "Left": 0xFF51, "Up": 0xFF52, "Right": 0xFF53, "Down": 0xFF54,
         "Prior": 0xFF55, "Next": 0xFF56, "End": 0xFF57, "Insert": 0xFF63, "space": 0x20, "minus": 0x2D,
         "equal": 0x3D, "plus": 0x2B, "period": 0x2E, "comma": 0x2C, "slash": 0x2F, "semicolon": 0x3B,
         **{f"F{n}": 0xFFBE + n - 1 for n in range(1, 13)}}
NAMES = {v: k for k, v in NAMED.items()}


def _load(path: Path | None, default: dict) -> dict:
    if path is not None and path.exists():
        return json.loads(path.read_text())
    return json.loads(json.dumps(default))


class FakeScreen:
    """A W×H screen of one colour (`look`), its pointer, and the keys and buttons down."""

    def __init__(self, width: int = 1280, height: int = 800, folder: Path | None = None):
        self.path = Path(folder) / "screen.json" if folder is not None else None
        self.s = _load(self.path, {"width": width, "height": height, "keys": {}, "buttons": [], "events": [],
                                   "typed": "", "look": 0, "pointer": [0, 0], "grabs": 0})

    def _save(self) -> None:
        if self.path is not None:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.s))
            tmp.replace(self.path)

    def _reload(self) -> None:
        if self.path is not None and self.path.exists():
            self.s = json.loads(self.path.read_text())

    # -- the screen
    def size(self):
        self._reload()
        return self.s["width"], self.s["height"]

    def grab(self):
        self._reload()
        w, h, look = self.s["width"], self.s["height"], self.s["look"]
        self.s["grabs"] += 1
        self._save()
        px = bytes([(look * 37) % 256, (look * 91) % 256, 200, 0])          # B G R X
        return px * (w * h), w, h, dh.PixelFormat(32, w * 4, 0xFF0000, 0xFF00, 0xFF, True)

    # -- input
    def motion(self, x, y):
        self._reload()
        self.s["pointer"] = [x, y]
        self.s["events"].append(["move", x, y])
        self._save()

    def button(self, n, press):
        self._reload()
        b = set(self.s["buttons"])
        (b.add if press else b.discard)(n)
        self.s["buttons"] = sorted(b)
        self.s["events"].append(["button", n, press])
        self._save()

    def keysym(self, name):
        if name in NAMED:
            return NAMED[name]
        return ord(name) if len(name) == 1 else 0

    def key(self, sym, press):
        self._reload()
        code = str(sym)                     # keycodes are the keysyms here
        if press:
            ch = chr(sym - 0x01000000) if sym >= 0x01000000 else chr(sym) if sym < 0xFF00 else ""
            self.s["keys"][code] = NAMES.get(sym) or ch.lower() or f"0x{sym:x}"
            self.s["typed"] += {0xFF0D: "\n", 0xFF09: "\t"}.get(sym, ch)
        else:
            self.s["keys"].pop(code, None)
        self.s["events"].append(["key", sym, press])
        self._save()

    def keycode(self, code, press):
        self.key(int(code), press)

    def sync(self):
        pass

    def down_keys(self):
        self._reload()
        return [(int(c), n) for c, n in self.s["keys"].items()]

    def down_buttons(self):
        self._reload()
        return list(self.s["buttons"])

    def windows(self):
        return [{"title": "Fixture", "app": "fixture_app.py", "focused": True, "rect": [0, 0, 400, 300]}]


def node(role_name: str, name: str = "", rect=(0, 0, 0, 0), *, role: int = 0, states=("showing", "visible",
         "enabled", "sensitive"), interfaces=("Component",), children=(), text=None, actions=(), extra_states=()):
    return {"role": role, "role_name": role_name, "name": name, "description": "", "rect": list(rect),
            "states": list(states) + list(extra_states), "interfaces": list(interfaces), "children": list(children),
            "text": text, "actions": list(actions)}


SECRET = "hunter2-Sekr1t"


def login_tree() -> dict:
    """A small app: a frame with a label, a user-name entry, a password field (whose text is SECRET), a multi-line
    entry, a check box, a button, a disabled button, a hidden button and one off the screen."""
    t = {
        "app": node("application", "fixture", children=["frame"], interfaces=()),
        "frame": node("frame", "Fixture", (0, 0, 400, 300), children=["title", "user", "pw", "notes", "remember",
                                                                       "login", "off", "hidden", "later"]),
        "title": node("label", "Sign in", (10, 5, 200, 20)),
        "user": node("entry", "User name", (10, 30, 200, 24), interfaces=("Component", "Text", "EditableText"),
                     text="alice", extra_states=("single_line", "editable", "focusable")),
        "pw": node("password text", "Password", (10, 60, 200, 24), role=40,
                   interfaces=("Component", "Text", "EditableText"), text=SECRET, children=["pwinner"]),
        "pwinner": node("label", "inside the password field", (12, 62, 50, 20), text=SECRET),
        "notes": node("entry", "Notes", (10, 90, 300, 80), interfaces=("Component", "Text", "EditableText"),
                      text="", extra_states=("multi_line", "editable")),
        "remember": node("check box", "Remember me", (10, 180, 120, 20), interfaces=("Component", "Action"),
                         actions=["toggle"]),
        "login": node("push button", "Log in", (10, 210, 80, 30), interfaces=("Component", "Action"),
                      actions=["click"]),
        "off": node("push button", "Off screen", (5000, 10, 80, 30), interfaces=("Component", "Action"),
                    actions=["click"]),
        "hidden": node("push button", "Hidden", (100, 210, 80, 30), states=("enabled", "visible"),
                       interfaces=("Component", "Action"), actions=["click"]),
        "later": node("push button", "Later", (200, 210, 80, 30), states=("showing", "visible"),
                      interfaces=("Component", "Action"), actions=["click"]),
    }
    return {"apps": ["app"], "nodes": t}


class FakeBus:
    """A scripted accessibility tree. A node's `hang` makes its read take that many seconds (a stuck app); a node
    missing from `nodes` is gone; `info_fails` makes its read raise (an app that did not answer in time);
    `on_focus` is a dict of fields the node takes when it gets the focus (an entry that turns into a password
    field); `act_lost` makes `do_action` and `insert_text` apply and then raise TimeoutError (the answer was lost).
    Children are given one lookup at a time (`lookups` counts them). Every text read, action, focus and insert is
    recorded in `log`."""

    def __init__(self, tree: dict | None = None, folder: Path | None = None):
        self.tree_path = Path(folder) / "tree.json" if folder is not None else None
        self.log_path = Path(folder) / "bus.json" if folder is not None else None
        self.tree = tree if tree is not None else _load(self.tree_path, login_tree())
        self.log = _load(self.log_path, {"text": [], "acted": [], "focus": [], "insert": []})
        self.lookups = 0

    def _reload(self) -> None:
        if self.tree_path is not None and self.tree_path.exists():
            self.tree = json.loads(self.tree_path.read_text())

    def _note(self, kind: str, item: Any) -> None:
        self.log[kind].append(item)
        if self.log_path is not None:
            self.log_path.write_text(json.dumps(self.log))

    def _node(self, obj) -> dict:
        n = self.tree["nodes"].get(obj)
        if n is None:
            raise RuntimeError(f"no such object {obj}")
        if n.get("hang"):
            time.sleep(n["hang"])
        return n

    def _apply_lost(self, obj) -> None:
        if self._node(obj).get("act_lost"):
            raise TimeoutError("the app did not answer in time")

    def apps(self):
        self._reload()
        for a in list(self.tree["apps"]):
            self.lookups += 1
            yield a

    def info(self, obj):
        n = self._node(obj)
        if n.get("info_fails"):
            raise TimeoutError("the app did not answer in time")
        return dh.Node(n["role"], n["role_name"], n["name"], n.get("description", ""), frozenset(n["states"]),
                       frozenset(n["interfaces"]), tuple(n["rect"]) if "Component" in n["interfaces"] else None)

    def children(self, obj):
        for child in list(self._node(obj)["children"]):
            self.lookups += 1
            yield child

    def text(self, obj, limit):
        self._note("text", obj)
        t = self._node(obj).get("text")
        return None if t is None else t[:limit]

    def action_names(self, obj):
        return list(self._node(obj)["actions"])

    def do_action(self, obj, index):
        self._note("acted", [obj, self._node(obj)["actions"][index]])
        self._apply_lost(obj)
        return True

    def grab_focus(self, obj):
        self._note("focus", obj)
        n = self._node(obj)
        n.update(n.pop("on_focus", None) or {})
        return "focusable" in n["states"] or "editable" in n["states"]

    def insert_text(self, obj, text):
        n = self._node(obj)
        self._note("insert", [obj, len(text)])
        n["text"] = (n.get("text") or "") + text
        self._apply_lost(obj)
        return True
