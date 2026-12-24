"""V2 C4's review (docs/V2-review-c4.md): each finding reproduced offline, on the fakes, and fixed.

The helper's findings run in this process on tests/fake_desk.py's screen and bus (and, for X11's key emulation, a
fake Xlib display below); the backend's through tests/fake_ssh.py, tests/fake_podman.py and
tests/fake_desk_helper.py as in tests/test_v2_c4.py; the gate's on scout/computer/fake.py's FakeBackend.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fake_desk  # noqa: E402

dh = fake_desk.dh
SECRET = fake_desk.SECRET


def helper(tree: dict | None = None, screen=None, **kw):
    return dh.Helper(screen or fake_desk.FakeScreen(), fake_desk.FakeBus(tree), spawn=lambda argv: None, **kw)


def ask(h, op: str, **args) -> dict:
    return h.handle(json.dumps({"id": 1, "op": op, "args": args}))


def ok(h, op: str, **args):
    out = ask(h, op, **args)
    assert out["ok"], out
    return out["value"]


def by_name(table, name):
    return next(e for e in table if e["name"] == name)


# ============================================================ 1: an element that becomes a password field
def test_a_field_that_turns_into_a_password_field_when_focused_gets_no_text():
    tree = fake_desk.login_tree()
    tree["nodes"]["user"]["on_focus"] = {"role": 40, "role_name": "password text"}
    h = helper(tree)
    user = by_name(ok(h, "elements")["elements"], "User name")
    out = ask(h, "act", element=user, action="type", text="typed-words")
    assert not out["ok"] and out["code"] == "refused" and "password" in out["error"]
    assert h.bus.log["insert"] == [] and "typed-words" not in h.screen.s["typed"]


def test_the_keys_fallback_checks_the_field_again_before_typing():
    tree = fake_desk.login_tree()
    notes = tree["nodes"]["notes"]
    notes["interfaces"] = ["Component", "Text"]                              # no EditableText: keys
    notes["states"] += ["focusable"]
    notes["on_focus"] = {"role": 40, "role_name": "password text"}
    h = helper(tree)
    out = ask(h, "act", element=by_name(ok(h, "elements")["elements"], "Notes"), action="type", text="typed")
    assert not out["ok"] and "password" in out["error"] and "typed" not in h.screen.s["typed"]


# ============================================================ 2: a read that fails makes the table incomplete
def test_a_failed_read_makes_the_table_partial():
    tree = fake_desk.login_tree()
    tree["nodes"]["pw"]["info_fails"] = True
    out = ok(helper(tree), "elements")
    assert dh.PASSWORD_LABEL not in [e["name"] for e in out["elements"]]
    assert out["partial"] and "could not be read" in out["partial"]
    tree = fake_desk.login_tree()
    assert ok(helper(tree), "elements")["partial"] is None


# ============================================================ 3: a password field's name and description
def test_a_password_fields_name_and_description_never_reach_the_table():
    tree = fake_desk.login_tree()
    tree["nodes"]["pw"]["name"] = ""
    tree["nodes"]["pw"]["description"] = SECRET                             # an app that puts the text there
    h = helper(tree)
    table = ok(h, "elements")["elements"]
    pw = next(e for e in table if e["password"])
    assert pw["name"] == dh.PASSWORD_LABEL and pw["role"] == "password text" and pw["value"] is None
    assert SECRET not in json.dumps(table)
    out = ok(h, "act", element=by_name(table, "Log in"), action="press")    # _find's re-read: the same label
    assert out == "ax-press"


class _Obj:
    """One accessible as python3-gi gives it, recording which calls were made."""

    def __init__(self, role: int, role_name: str):
        self.role, self.role_name, self.calls = role, role_name, []

    def get_role(self):
        self.calls.append("role")
        return self.role

    def get_role_name(self):
        self.calls.append("role_name")
        return self.role_name

    def get_name(self):
        self.calls.append("name")
        return SECRET

    def get_description(self):
        self.calls.append("description")
        return SECRET

    def get_state_set(self):
        return SimpleNamespace(get_states=lambda: [SimpleNamespace(value_nick="showing")])

    def get_interfaces(self):
        return ["Component"]


def _atspi():
    bus = object.__new__(dh.AtspiBus)
    rect = SimpleNamespace(x=1, y=2, width=30, height=10)
    bus.A = SimpleNamespace(Component=SimpleNamespace(get_extents=lambda obj, kind: rect),
                            CoordType=SimpleNamespace(SCREEN=0))
    return bus


def test_the_bus_asks_a_password_field_for_no_name_or_description():
    bus = _atspi()
    for role, role_name in ((40, "Passworttext"), (61, "password text")):
        obj = _Obj(role, role_name)
        n = bus.info(obj)
        assert "name" not in obj.calls and "description" not in obj.calls
        assert (n.name, n.description, n.extents) == ("", "", (1, 2, 30, 10))
    other = _Obj(61, "entry")
    assert bus.info(other).name == SECRET and "name" in other.calls


# ============================================================ 4: a press whose answer was lost
def test_a_press_whose_answer_was_lost_is_not_pressed_again_with_the_pointer():
    tree = fake_desk.login_tree()
    tree["nodes"]["login"]["act_lost"] = True
    h = helper(tree)
    out = ask(h, "act", element=by_name(ok(h, "elements")["elements"], "Log in"), action="press")
    assert not out["ok"] and out["code"] == "timeout" and "may or may not" in out["error"]
    assert h.bus.log["acted"] == [["login", "click"]]                        # once, by accessibility
    assert not [e for e in h.screen.s["events"] if e[0] == "button"]         # and never by the pointer


def test_a_declined_press_still_falls_back_to_the_pointer():
    class Declines(fake_desk.FakeBus):
        def do_action(self, obj, index):
            self._note("acted", [obj, "declined"])
            return False
    h = dh.Helper(fake_desk.FakeScreen(), Declines(), spawn=lambda argv: None)
    assert ok(h, "act", element=by_name(ok(h, "elements")["elements"], "Log in"), action="press") == "pointer-press"
    assert ["button", 1, True] in h.screen.s["events"]


def test_an_insert_whose_answer_was_lost_is_not_typed_again():
    tree = fake_desk.login_tree()
    tree["nodes"]["user"]["act_lost"] = True
    h = helper(tree)
    out = ask(h, "act", element=by_name(ok(h, "elements")["elements"], "User name"), action="type", text="abc")
    assert not out["ok"] and out["code"] == "timeout" and "abc" not in h.screen.s["typed"]
    assert h.bus.log["insert"] == [["user", 3]]


# ============================================================ 8: one text event past its deadline
def test_one_long_text_event_is_cut_at_its_deadline_and_lets_go():
    t = [0.0]
    h = helper(clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + 1))
    out = ask(h, "post", events=[{"t": "key_down", "k": "Shift_L"}, {"t": "text", "s": "abcde"}], seconds=2)
    assert not out["ok"] and out["code"] == "timeout"
    assert len(h.screen.s["typed"]) < 5 and h.screen.s["keys"] == {}


def test_one_long_scroll_is_cut_at_its_deadline():
    t = [0.0]

    class Slow(fake_desk.FakeScreen):
        def button(self, n, press):
            super().button(n, press)
            if not press:
                t[0] += 1
    h = helper(screen=Slow(), clock=lambda: t[0])
    out = ask(h, "post", events=[{"t": "scroll", "dx": 0, "dy": -20}], seconds=2)
    assert not out["ok"] and out["code"] == "timeout"
    assert len([e for e in h.screen.s["events"] if e[0] == "button" and e[2]]) < 20 and h.screen.s["buttons"] == []


# ============================================================ 9: X11 key emulation
class FakeX:
    """Just enough of python3-xlib for X11Screen's keys: a keyboard map of two columns, XTest presses, the keymap."""
    KeyPress, KeyRelease, ButtonPress, ButtonRelease, MotionNotify = 2, 3, 4, 5, 6
    Button1Mask, Button2Mask, Button3Mask, Button4Mask, Button5Mask = (1 << 8, 1 << 9, 1 << 10, 1 << 11, 1 << 12)
    SYMS = {"Shift_L": 0xFFE1, "Shift_R": 0xFFE2}

    def __init__(self):
        self.rows = {8: [0xFFE1, 0], 9: [ord("a"), ord("A")], 10: [0xFFE2, 0], 11: [0, 0]}   # 11: the only spare
        self.down: set[int] = set()
        self.buttons: set[int] = set()
        self.typed = ""
        self.display = SimpleNamespace(info=SimpleNamespace(min_keycode=8, max_keycode=11))
        root = SimpleNamespace(query_pointer=lambda: SimpleNamespace(mask=sum(
            getattr(FakeX, f"Button{b}Mask") for b in self.buttons if b <= 5)))
        self._screen = SimpleNamespace(root=root)
        self.xk = SimpleNamespace(XK_Shift_L=0xFFE1, XK_Shift_R=0xFFE2, string_to_keysym=lambda name: self.SYMS.get(name, ord(name) if len(name) == 1
                                                                               else 0))
        self.xtest = SimpleNamespace(fake_input=self.fake_input)

    def screen(self):
        return self._screen

    def get_keyboard_mapping(self, first, count):
        return [tuple(self.rows[c]) for c in range(first, first + count)]

    def change_keyboard_mapping(self, code, rows):
        self.rows[code] = list(rows[0])

    def sync(self):
        pass

    def keycode_to_keysym(self, code, index):
        return self.rows.get(code, [0])[index]

    def query_keymap(self):
        out = [0] * 32
        for c in self.down:
            out[c // 8] |= 1 << (c % 8)
        return out

    def fake_input(self, d, kind, detail=0, **kw):
        if kind == self.KeyPress:
            self.down.add(detail)
            if detail not in (8, 10):
                shifted = bool(self.down & {8, 10})
                sym = self.rows[detail][1 if shifted else 0]
                self.typed += chr(sym - 0x01000000 if sym >= 0x01000000 else sym)
        elif kind == self.KeyRelease:
            self.down.discard(detail)
        elif kind == self.ButtonPress:
            self.buttons.add(detail)
        elif kind == self.ButtonRelease:
            self.buttons.discard(detail)

    def x11(self):
        return dh.X11Screen(parts=(self, self, self.xk, self.xtest))


def test_typing_a_capital_keeps_a_shift_held_on_purpose():
    x = FakeX()
    s = x.x11()
    s.key(0xFFE1, True)                                                       # hold shift
    s.key(ord("A"), True)
    s.key(ord("A"), False)
    assert 8 in x.down and x.typed == "A"                                     # shift is still held
    s.key(0xFFE1, False)
    assert x.down == set()
    s.key(ord("A"), True)                                                     # no shift held: pressed for it
    assert x.down == {8, 9}
    s.key(ord("A"), False)
    assert x.down == set() and x.typed == "AA"


def test_characters_on_no_key_give_their_borrowed_keycode_back():
    x = FakeX()
    s = x.x11()
    for ch in "λΩλ":
        sym = 0x01000000 + ord(ch)
        s.key(sym, True)
        assert x.rows[11] == [sym, sym]
        s.key(sym, False)
        assert x.rows[11] == [0, 0] and x.down == set()                       # given back at the release
    s.key(0x01000000 + ord("λ"), True)                                        # cut short: cleanup gives it back
    h = dh.Helper(s, None)
    assert ok(h, "release_all") and x.rows[11] == [0, 0] and x.down == set()
    s.key(0x01000000 + ord("Ω"), True)
    assert x.rows[11][0] == 0x01000000 + ord("Ω")


# ============================================================ 10: a wheel press cut short
def test_a_scroll_cut_between_wheel_down_and_up_is_let_go():
    class Breaks(fake_desk.FakeScreen):
        def button(self, n, press):
            if n > 3 and not press:
                raise OSError("the X connection broke")
            super().button(n, press)
    screen = Breaks()
    h = helper(screen=screen)
    out = ask(h, "post", events=[{"t": "scroll", "dx": 0, "dy": 2}])
    assert not out["ok"]
    released = [e for e in screen.s["events"] if e[0] == "button" and not e[2]]
    assert released == [] and 4 in screen.s["buttons"]                        # its release could not go through
    Breaks.button = fake_desk.FakeScreen.button                               # the next release_all can
    assert "mouse_wheel_up" in ok(h, "held") and ok(h, "release_all") == ["mouse_wheel_up"]
    assert screen.s["buttons"] == [] and ok(h, "held") == []


def test_wheel_buttons_six_and_seven_are_followed_by_the_helper():
    x = FakeX()
    s = x.x11()
    h = dh.Helper(s, None)
    s.button(4, True)
    assert s.down_buttons() == [4]                                            # the mask has bits for 4 and 5
    h.wheel.add(6)                                                            # 6 and 7 have none
    x.buttons.add(6)
    assert sorted(ok(h, "release_all")) == ["mouse_wheel_left", "mouse_wheel_up"] and x.buttons == set()


# ============================================================ 11: a wide tree
def test_a_node_with_ten_thousand_children_costs_no_more_lookups_than_the_budget():
    kids = {f"b{i}": fake_desk.node("push button", f"B{i}", (i % 1000, i // 1000 * 30, 10, 10)) for i in range(10_000)}
    kids["app"] = fake_desk.node("application", "wide", children=list(kids), interfaces=())
    h = helper({"apps": ["app"], "nodes": kids})
    out = ok(h, "elements")
    assert "nodes" in out["partial"]
    assert h.bus.lookups <= dh.MAX_NODES + 2, h.bus.lookups


def test_children_below_the_depth_limit_are_not_listed(monkeypatch):
    monkeypatch.setattr(dh, "MAX_DEPTH", 2)
    nodes = {"app": fake_desk.node("application", "deep", children=["f"], interfaces=()),
             "f": fake_desk.node("frame", "F", (0, 0, 100, 100), children=["p"]),
             "p": fake_desk.node("panel", "P", (0, 0, 100, 100), children=[f"k{i}" for i in range(500)])}
    nodes |= {f"k{i}": fake_desk.node("push button", f"K{i}", (1, 1, 5, 5)) for i in range(500)}
    h = helper({"apps": ["app"], "nodes": nodes})
    out = ok(h, "elements")
    assert "deeper" in out["partial"] and h.bus.lookups <= 3


def test_the_bus_looks_children_up_one_at_a_time():
    class Wide:
        looked = 0

        def get_child_count(self):
            return 10_000

        def get_child_at_index(self, i):
            Wide.looked += 1
            return ("child", i)
    kids = _atspi().children(Wide())
    assert [next(kids) for _ in range(3)] == [("child", 0), ("child", 1), ("child", 2)] and Wide.looked == 3
    bus = _atspi()
    bus.desktop = Wide()
    next(iter(bus.apps()))
    assert Wide.looked == 4
