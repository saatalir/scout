"""The second-model review of C11 (Linux X11) and C12 (macOS), 2026-12-25: one test per finding, each failing before
its fix. Offline, on the fakes of tests/fake_local.py and tests/fake_mac.py; nothing touches the real OS.

The shared fixes live in scout/computer/local.py (`LocalBackend`) and are tested on both platforms."""

from __future__ import annotations

import threading

import pytest

import fake_local as fl
import fake_mac as fm
from scout.approvals import ApprovalPolicy
from scout.computer import commands as c
from scout.computer import events as ev
from scout.computer import local_mac as lm
from scout.computer import local_x11 as lx
from scout.computer import person
from scout.computer.backend import Element
from scout.computer.driver import Driver
from fake_desk import node


# ----------------------------------------------------------------------------------------------------- helpers
def table_of(b) -> dict[int, Element]:
    r = b.elements(5.0)
    assert r.ok, r.error
    return {e.id: e for e in r.value}


def by_name(b, name: str) -> Element:
    return next(e for e in table_of(b).values() if e.name == name)


def drive(b, text: str, *, mode: str = "auto", yes: bool = True):
    elements = table_of(b)
    frame = b.capture(5.0).value
    t = c.parse(text, coords="pixels", size=(frame.width, frame.height), elements=elements)
    assert t.ok, t.reasons()
    d = Driver(b, ApprovalPolicy(mode), sleep=lambda s: None, ask_human=lambda s: yes)
    return d.run(t.runnable, frame.mapping)


def statuses(out) -> list[str]:
    return [r.status for r in out.turn.lines]


def x11(**kw):
    b, screen, bus, source, probe, clock = fl.local_backend(**kw)
    r = b.connect()
    assert r.ok, r.error
    return b, screen, bus, source, probe, clock


def mac(**kw):
    b, screen, ax, source, probe, clock, inp = fm.mac_backend(**kw)
    r = b.connect()
    assert r.ok, r.error
    return b, screen, ax, source, probe, clock, inp


def keys_down(screen) -> list:
    return [e for e in screen.s["events"] if e[0] == "key" and e[2]]


def from_another_thread(fn) -> None:
    """The monitor's callback as the real source runs it: on its own thread, while this one holds the backend."""
    t = threading.Thread(target=fn)
    t.start()
    t.join(5.0)


# ===================================================================== C11 #1: a covered password field has the focus
def password_under_chat() -> dict:
    tree = fl.two_apps()
    nodes = tree["nodes"]
    nodes["term"]["states"] = [s for s in nodes["term"]["states"] if s != "focused"]
    nodes["pw"] = node("password text", "Password", (650, 100, 80, 30), role=40,
                       interfaces=("Component", "Text", "EditableText"), text="hunter2",
                       extra_states=("focused", "focusable"))
    nodes["edframe"]["children"].append("pw")
    return tree


def test_c11_1_keys_are_refused_when_the_focused_field_is_a_covered_password_field():
    b, screen, *_ = x11(drive=True, tree=password_under_chat())
    assert "Password" not in {e.name for e in table_of(b).values()}       # the frame does not show it
    assert "the field with the focus is covered" in (b.partial or "")
    out = drive(b, 'type "example"')
    assert statuses(out) == ["refused"] and "password field" in out.turn.lines[0].detail
    assert screen.s["typed"] == "" and keys_down(screen) == []


def test_c11_1_keys_are_refused_when_the_focused_field_is_covered_or_unknown():
    tree = fl.two_apps()
    tree["nodes"]["term"]["states"] = [s for s in tree["nodes"]["term"]["states"] if s != "focused"]
    tree["nodes"]["save"]["extra_states"] = []
    tree["nodes"]["save"]["states"] = tree["nodes"]["save"]["states"] + ["focused"]   # Save, under the chat
    b, screen, *_ = x11(drive=True, tree=tree)
    r = b.post([ev.Text("hi")])
    assert not r.ok and "not on what Scout may see" in r.error and screen.s["typed"] == ""
    tree["nodes"]["save"]["states"].remove("focused")                     # nothing has the focus
    r = b.post([ev.Text("hi")])
    assert not r.ok and "cannot be read" in r.error and screen.s["typed"] == ""


# ===================================================================== C11 #2, C12 #5: where keys really go
def test_c11_2_keys_are_refused_when_x11_input_focus_is_another_apps():
    b, screen, *_ = x11(drive=True)
    screen.focus_pid = fl.CHAT                     # _NET_ACTIVE_WINDOW says Gedit; the X input focus is the chat's
    out = drive(b, 'type "hello"')
    assert statuses(out) == ["refused"] and "keyboard focus is in another app" in out.turn.lines[0].detail
    assert screen.s["typed"] == "" and keys_down(screen) == []
    screen.focus_pid = None                        # the X server cannot say: refused too
    assert not b.post([ev.KeyDown("a"), ev.KeyUp("a")]).ok and keys_down(screen) == []
    screen.focus_pid = "front"
    assert b.post([ev.Text("ok")]).ok and screen.s["typed"] == "ok"


@pytest.mark.parametrize("keys", [["alt", "tab"], ["cmd"], ["cmd", "e"], ["ctrl", "alt", "t"], ["alt", "f2"],
                                  ["ctrl", "alt", "delete"], ["alt", "space"]])
@pytest.mark.parametrize("mode", ["auto", "deny"])
def test_c11_2_c12_5_desktop_wide_shortcuts_are_refused_on_x11_before_any_key_goes_down(keys, mode):
    b, screen, *_ = x11(drive=True)
    out = drive(b, f"press {'+'.join(keys)}", mode=mode)
    assert statuses(out) in (["refused"], ["denied"]), out.turn.lines[0].detail
    assert keys_down(screen) == [] and b.held().value == []
    events = [ev.KeyDown(k) for k in keys] + [ev.KeyUp(k) for k in reversed(keys)]
    r = b.post(events)                             # straight to the backend: refused before the first key
    assert not r.ok and "outside the app Scout is bound to" in r.error and keys_down(screen) == []


def test_c12_5_ordinary_chords_still_go_and_typing_under_super_is_refused():
    b, screen, *_ = x11(drive=True)
    assert drive(b, "press ctrl+s").turn.lines[0].status == "done"
    assert not b.post([ev.KeyDown("ctrl"), ev.Text("x")]).ok and b.held().value == []


@pytest.mark.parametrize("chord", ["ctrl+f2", "ctrl+f3", "ctrl+f8", "f11", "ctrl+space", "cmd+space"])
def test_c12_5_macos_global_chords_are_refused_before_the_first_key_goes_down(chord):
    b, screen, ax, source, probe, clock, inp = mac(drive=True)
    keys = chord.split("+")
    r = b.post([ev.KeyDown(k) for k in keys] + [ev.KeyUp(k) for k in reversed(keys)])
    assert not r.ok and "macOS's own shortcut" in r.error
    assert [e for e in inp.events if e[0] == "key"] == []           # not even the modifier went down


# ===================================================================== C11 #3, C12 #3: the live pointer
def test_c11_3_a_click_is_refused_when_the_pointer_moved_since_scout_put_it():
    b, screen, *_ = x11(drive=True)
    assert b.post([ev.MouseMove(50, 40)]).ok
    screen.s["pointer"] = [900, 100]               # one move of the person's, onto the chat (below the threshold)
    r = b.post([ev.MouseDown("left"), ev.MouseUp("left")])
    assert not r.ok and "pointer moved" in r.error
    assert not [e for e in screen.s["events"] if e[0] == "button"]


def test_c12_3_a_scroll_goes_only_where_the_live_pointer_is_checked():
    b, screen, ax, source, probe, clock, inp = mac(drive=True)
    real_move = inp.move

    def move(x, y, held, flags):                  # the person moves the pointer onto Chat right after Scout's move
        real_move(x, y, held, flags)
        inp.pointer_at = (500.0, 60.0)
    inp.move = move
    r = b.post([ev.MouseMove(50, 60), ev.Scroll(0, -3)])
    assert not r.ok and "pointer moved" in r.error and not [e for e in inp.events if e[0] == "scroll"]
    inp.move = real_move
    assert b.post([ev.MouseMove(50, 60), ev.Scroll(0, -3)]).ok
    assert inp.scrolled_at == [(50.0, 60.0)]       # the scroll carries the point that was checked


def test_c12_3_takeover_forgets_where_scout_put_the_pointer():
    b, screen, ax, source, probe, clock, inp = mac(drive=True)
    assert b.post([ev.MouseMove(50, 60)]).ok and b._pointer_at == (50, 60)
    source.person("move")
    assert b._pointer_at is None


# ===================================================================== C11 #7, C12 #2: the person takes over mid-call
def test_c11_7_input_during_the_final_sync_lets_go_and_refuses_the_post():
    b, screen, bus, source, *_ = x11(drive=True)
    real_sync = screen.sync
    hit = []

    def sync():
        real_sync()
        if not hit:
            hit.append(1)
            from_another_thread(lambda: source.person("key_down"))
    screen.sync = sync
    r = b.post([ev.KeyDown("shift")])
    assert not r.ok and "using the computer" in r.error
    assert screen.s["keys"] == {} and b.held().value == []


def test_c11_7_the_monitor_dying_during_a_call_lets_go_once_the_call_ends():
    stops = []
    b, screen, bus, source, *_ = x11(drive=True, on_stop=stops.append)
    assert b.post([ev.KeyDown("shift")]).ok and b.held().value == ["shift"]
    real_grab = screen.grab

    def grab():
        from_another_thread(lambda: source.die())   # the monitor dies while the capture holds the backend
        return real_grab()
    screen.grab = grab
    assert b.capture(5.0).ok
    assert stops and screen.s["keys"] == {} and b.held().value == []


def test_c11_7_input_during_an_accessibility_focus_stops_the_insertion():
    b, screen, bus, source, *_ = x11(drive=False)
    name = by_name(b, "File name")
    real = bus.grab_focus

    def grab_focus(obj):
        source.person("key_down")
        return real(obj)
    bus.grab_focus = grab_focus
    r = b.act(name, "type", "secret plans")
    assert not r.ok and "using the computer" in r.error and bus.log["insert"] == []


def test_c12_2_a_keypress_during_capture_lets_go_of_what_scout_holds():
    b, screen, ax, source, probe, clock, inp = mac(drive=True)
    assert b.post([ev.MouseMove(50, 60), ev.KeyDown("shift")]).ok and b.held().value == ["shift"]
    screen.on_grab = lambda: from_another_thread(lambda: source.person("key_down"))
    assert b.capture(5.0).ok
    assert b.held().value == [] and inp.events[-1][:3] == ("key", 56, False)


def test_c12_2_takeover_during_action_discovery_stops_the_press():
    b, screen, ax, source, probe, clock, inp = mac(drive=False)
    ok = by_name(b, "OK")
    real = ax.actions

    def actions(el):
        source.person("key_down")
        return real(el)
    ax.actions = actions
    r = b.act(ok, "press")
    assert not r.ok and ax.log["performed"] == []


# ===================================================================== C12 #1, #9: the binding before each input
def test_c12_1_focus_moving_to_another_app_mid_typing_stops_the_next_character():
    b, screen, ax, source, probe, clock, inp = mac(drive=True)

    def on_key(code):
        screen.front_id = fm.CHAT_WIN             # Chat comes to the front after the first character
    inp.on_key = on_key
    r = b.post([ev.Text("ab")])
    assert not r.ok and inp.typed() == 1
    assert set(inp.pids) == {fm.EDIT}             # and that one went to the bound app's process only


def test_c12_1_a_press_is_refused_when_the_app_lost_the_front_during_the_lookup():
    b, screen, ax, source, probe, clock, inp = mac(drive=False)
    ok = by_name(b, "OK")
    real = b._lookup

    def lookup(element):
        got = real(element)
        screen.front_id = fm.CHAT_WIN
        return got
    b._lookup = lookup
    r = b.act(ok, "press")
    assert not r.ok and "not the app in front" in r.error and ax.log["performed"] == []


def test_c12_9_keys_are_refused_when_the_focused_window_is_on_another_display():
    apps = fm.textedit()
    other = fm.n("win2", "AXWindow", "Second", (700, 40, 300, 200),
                 children=[fm.n("f2", "AXTextArea", "", (710, 60, 200, 80), AXFocused=True)])
    apps[fm.EDIT].attrs["AXFocusedWindow"] = other
    apps[fm.EDIT].attrs["AXFocusedUIElement"] = other.kids[0]
    b, screen, ax, source, probe, clock, inp = mac(drive=True, apps=apps)
    r = b.post([ev.Text("x")])
    assert not r.ok and "focused window is not on what Scout may see" in r.error and inp.typed() == 0


# ===================================================================== C12 #7: a field that turns secure
def test_c12_7_a_field_that_turns_secure_when_focused_is_never_typed_into():
    apps = fm.textedit(focused=False)
    win = apps[fm.EDIT].kids[0]
    field = fm.n("turns", "AXTextField", "Account", (20, 160, 200, 20), AXEnabled=True, settable=("AXFocused",))
    win.kids.append(field)
    b, screen, ax, source, probe, clock, inp = mac(drive=True, apps=apps)
    el = by_name(b, "Account")
    assert not el.password
    real_set = ax.set

    def set_(e, name, value):
        ok = real_set(e, name, value)
        if e is field and name == "AXFocused":
            field.attrs["AXSubrole"] = "AXSecureTextField"
        return ok
    ax.set = set_
    r = b.act(el, "type", "hunter2")
    assert not r.ok and "password field" in r.error and inp.typed() == 0


# ===================================================================== C12 #13: one move of the person's pauses
def test_c12_13_the_first_pointer_move_of_the_person_pauses_scout():
    clock = fl.Clock()
    m = person.PersonMonitor(clock=clock)
    assert m.feed(person.InputEvent("move", clock(), own=True)) == person.IGNORE
    assert m.feed(person.InputEvent("move", clock())) == person.PAUSE and m.paused
    assert person.MOVES_TO_TAKE_OVER == 1
