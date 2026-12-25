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
    assert not r.ok and ("password field" in r.error or r.code == "changed") and inp.typed() == 0
    assert not [x for x in ax.log["set"] if x[1] in ("AXValue", "AXSelectedText")]
    field.attrs.pop("AXSubrole")                   # the insert itself also refuses a field secure at that moment
    with pytest.raises(lm.Refused, match="password field"):
        field.attrs["AXSubrole"] = "AXSecureTextField"
        b._insert(field, "x", {"password": False})


# ===================================================================== C12 #13: one move of the person's pauses
def test_c12_13_the_first_pointer_move_of_the_person_pauses_scout():
    clock = fl.Clock()
    m = person.PersonMonitor(clock=clock)
    assert m.feed(person.InputEvent("move", clock(), own=True)) == person.IGNORE
    assert m.feed(person.InputEvent("move", clock())) == person.PAUSE and m.paused
    assert person.MOVES_TO_TAKE_OVER == 1


# ===================================================================== C11 #5: the X server's word, never the client's
def _xlib_res(monkeypatch):
    import sys
    import types
    res = types.ModuleType("Xlib.ext.res")
    res.extname, res.LocalClientPIDMask = "X-Resource", 2
    monkeypatch.setitem(sys.modules, "Xlib", types.ModuleType("Xlib"))
    monkeypatch.setitem(sys.modules, "Xlib.ext", types.ModuleType("Xlib.ext"))
    monkeypatch.setitem(sys.modules, "Xlib.ext.res", res)
    sys.modules["Xlib.ext"].res = res


def test_c11_5_a_window_whose_claimed_pid_disagrees_with_x_resource_is_nobodys(monkeypatch):
    from test_v2_c11 import _XDisplay, _XWin, _x11
    from scout.computer import binding as bnd
    _xlib_res(monkeypatch)
    editor = _XWin(501, (0, 0, 800, 600), props={"_NET_WM_PID": [fl.EDITOR], "WM_STATE": [1]}, cls=("gedit", "Gedit"))
    liar = _XWin(601, (600, 0, 680, 400), props={"_NET_WM_PID": [fl.EDITOR], "WM_STATE": [1]}, cls=("chat", "Chat"))
    root = _XWin(1, (0, 0, 1280, 800), props={"_NET_ACTIVE_WINDOW": [501]}, children=[editor, liar])
    display = _XDisplay(res_pids={501: fl.EDITOR, 601: fl.CHAT}, focus=liar)
    x = _x11(root, display)
    windows, front = x.snapshot()
    assert [w.pid for w in windows] == [fl.EDITOR, None]                  # the chat says it is Gedit: unknown
    v = bnd.view(bnd.Binding("Gedit", bnd.ProcessId(fl.EDITOR, "5000"), "app"), windows, front, fl.FakeProbe(),
                 (0, 0, 1280, 800))
    assert v.allows(100, 100) and not v.allows(700, 100)                  # its pixels are blacked out
    assert x.input_focus_pid() == fl.CHAT                                 # and the keys go to the chat: refused
    display.res_pids = None
    assert x.input_focus_pid() is None and [w.pid for w in x.snapshot()[0]] == [None, None]


def test_c11_5_without_x_resource_the_x11_desktop_is_not_used(monkeypatch):
    from test_v2_c11 import _XDisplay, _XWin, _x11
    _xlib_res(monkeypatch)
    x = _x11(_XWin(1, (0, 0, 10, 10)), _XDisplay(res_pids=None))
    assert x.has_res() is False
    assert x.structure_serial() is None                    # not watching: frames are black, never guessed


# ===================================================================== C11 #4: a pop-up that came and went
def test_c11_4_a_window_mapped_and_gone_during_the_grab_blacks_out_the_frame():
    from test_v2_c11 import pixel
    b, screen, *_ = x11(drive=False)
    assert pixel(b.capture(5.0).value.png, 100, 100) != (0, 0, 0)        # the app is shown
    real = screen.grab

    def grab():                                           # a chat pop-up maps over Gedit and unmaps: same snapshots
        screen.changes += 2
        return real()
    screen.grab = grab
    assert pixel(b.capture(5.0).value.png, 100, 100) == (0, 0, 0)
    screen.grab = real
    screen.structure_serial = None                        # a screen that cannot say: black too (fail closed)
    assert pixel(b.capture(5.0).value.png, 100, 100) == (0, 0, 0)


# ===================================================================== C11 #8: the person's XTest input
def test_c11_8_xtest_events_scout_did_not_post_are_the_persons():
    stops = []
    b, screen, bus, source, probe, clock = x11(drive=True, on_stop=stops.append)
    assert b.post([ev.MouseMove(50, 40), ev.Text("ab"), ev.Scroll(0, -2), ev.KeyDown("ctrl"), ev.KeyUp("ctrl")]).ok
    assert not b.monitor.paused and b.monitor.own > 0                    # Scout's own posts: never a pause
    clock.advance(1.0)
    assert source.own("key_down") == person.PAUSE                        # a remote-control client's key: the person
    clock.advance(0.2)
    source.push_fn(person.InputEvent("key_down", clock(), escape=True, own=True))
    clock.advance(0.2)
    assert source.push_fn(person.InputEvent("key_down", clock(), escape=True, own=True)) == person.STOP
    assert stops and "Escape pressed twice" in stops[0]


# ===================================================================== C11 #10: no inventory of the person's apps
def test_c11_10_a_failed_bind_names_only_the_app_asked_for():
    b, *_ = fl.local_backend(app="missing")
    r = b.connect()
    assert not r.ok and "'missing'" in r.error
    assert "Chat" not in r.error and "Gedit" not in r.error and "apps there" not in r.error


# ===================================================================== C11 #9, C12 #12: Scout's own terminal and host app
class _Tmux:
    def __init__(self, stdout="", code=0):
        self.stdout, self.code, self.calls = stdout, code, []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        return type("R", (), {"returncode": self.code, "stdout": self.stdout})()


def _terminal_scene():
    """Scout (pid 4000) under a tmux server (3000, detached: no terminal above it); the attached tmux client (5000)
    runs in a shell (5100) of GNOME Terminal (300), whose window is on the screen."""
    from scout.computer import binding as bnd
    windows = [bnd.Window(fl.EDITOR_WIN, 300, fl.EDITOR_RECT, True, "Gnome-terminal", "~", ("gnome-terminal",))]
    probe = fl.FakeProbe({300: "100", 3000: "200", 4000: "300", 5000: "400", 5100: "500"},
                         {4000: 3000, 3000: 1, 5000: 5100, 5100: 300, 300: 1})
    return windows, probe


def test_c11_9_scout_never_binds_the_terminal_that_shows_its_tmux_session(monkeypatch):
    import os
    monkeypatch.setattr(os, "getpid", lambda: 4000)
    windows, probe = _terminal_scene()
    tmux = _Tmux("5000\n")
    b, *_ = fl.local_backend(app="Gnome-terminal", windows=windows, front=fl.EDITOR_WIN, probe=probe, own_pids=None,
                             environ={"TMUX": "/tmp/tmux-1/default,3000,0"}, run=tmux)
    r = b.connect()
    assert not r.ok and "terminal Scout runs in" in r.error
    assert tmux.calls == [["tmux", "-S", "/tmp/tmux-1/default", "list-clients", "-F", "#{client_pid}"]]
    for env, run, says in (({"TMUX": "/tmp/t,3000,0"}, _Tmux(""), "tmux lists no attached client"),
                           ({"TMUX": "/tmp/t,3000,0"}, _Tmux("", code=1), "tmux lists no attached client"),
                           ({"STY": "1234.pts-0.host"}, None, "GNU screen")):
        b, *_ = fl.local_backend(app="Gnome-terminal", windows=windows, probe=probe, own_pids=None, environ=env,
                                 run=run)
        r = b.connect()
        assert not r.ok and says in r.error
    b, *_ = fl.local_backend(app="Gnome-terminal", windows=windows, probe=probe, own_pids=None, environ={})
    assert b.connect().ok                                  # outside tmux, this terminal is not Scout's: it binds


def test_c12_12_a_detached_launch_never_binds_its_own_host_app():
    from scout.computer import binding as bnd
    windows = [bnd.Window(fm.EDIT_WIN, fm.EDIT, fm.EDIT_RECT, True, "Code", "main.py", ("com.microsoft.VSCode",))]
    b, *_ = fm.mac_backend(app="Code", windows=windows, own_pids=None, environ={"TERM_PROGRAM": "vscode"},
                           bundles={"com.microsoft.VSCode": [fm.EDIT]})
    r = b.connect()
    assert not r.ok and "terminal Scout runs in" in r.error          # found by TERM_PROGRAM's bundles
    b, *_ = fm.mac_backend(app="Code", windows=windows, own_pids=None, environ={"TERM_PROGRAM": "vscode"},
                           bundles={})
    r = b.connect()
    assert not r.ok and "cannot be found among the running apps" in r.error     # unresolved: refused
    b, *_ = fm.mac_backend(app="Code", windows=windows, own_pids=None, environ={"TERM_PROGRAM": "SomeTerm"})
    assert not b.connect().ok


# ===================================================================== C11 #6: an unattended resume of an older record
def test_c11_6_an_unattended_resume_never_adopts_your_own_desktop(monkeypatch, capsys):
    import scout.cli
    from scout.task import TaskRecord
    rec = TaskRecord.create("Type a line.", tor=False)
    rec.desktop, rec.app = None, None                    # a record made before C11: no desktop stored
    rec.status, rec.pause_reason = "waiting", "model-timeout"
    rec.save()
    made = []
    import scout.agent
    monkeypatch.setattr(scout.agent, "Scout", lambda *a, **k: made.append(1) or (_ for _ in ()).throw(AssertionError))
    code = scout.cli.main(["resume", rec.id, "--unattended", "--desktop", "local", "--app", "gedit"])
    assert code == 0 and made == []
    assert "your own desktop" in capsys.readouterr().out
    assert TaskRecord.load(rec.id).desktop is None        # nothing fixed for a run that did not start


# ===================================================================== C12 #4: the Apple menu and the menu bar's covers
def test_c12_4_the_apple_menu_is_never_shown_whatever_the_order_of_the_menu_bar():
    from test_v2_c11 import pixel
    apps = fm.textedit()
    bar = apps[fm.EDIT].attrs["AXMenuBar"]
    bar.kids = [bar.kids[1], bar.kids[0], bar.kids[2]]        # the app's menu first, the Apple menu second
    b, screen, ax, source, probe, clock, inp = mac(drive=True, apps=apps)
    names = {e.name for e in table_of(b).values()}
    assert "Apple" not in names and "File" in names
    v = b.view()
    assert not any(k[0] <= 15 < k[0] + k[2] and k[1] <= 11 < k[1] + k[3] for k in v.keep)
    assert pixel(b.capture(5.0).value.png, 15 * fm.SCALE, 11 * fm.SCALE) == (0, 0, 0)
    assert not b.post([ev.MouseMove(15, 11)]).ok


def test_c12_4_a_window_stacked_above_the_menu_bar_at_its_level_covers_it():
    from scout.computer import binding as bnd
    windows = fm.default_windows() + [bnd.Window(77, fm.CHAT, (105, 0, 50, 22), True, "Chat", "popup")]
    b, screen, ax, source, probe, clock, inp = mac(drive=True, windows=windows)
    screen.levels[77] = 24                                  # the menu bar's own level, above it in the stack
    v = b.view()
    assert not v.allows(130, 11) and v.allows(70, 11)       # File is covered; the TextEdit menu is not
    assert not b.post([ev.MouseMove(130, 11)]).ok
    screen.menu_bar = None                                  # no menu bar window known: no menu at all
    assert not b.view().allows(70, 11)


# ===================================================================== C12 #6: a label that is a secure field
def test_c12_6_a_label_reference_to_a_secure_field_is_never_read():
    apps = fm.textedit()
    win = apps[fm.EDIT].kids[0]
    pw = next(k for k in win.kids if k.id == "pw")
    fname = next(k for k in win.kids if k.id == "fname")
    fname.attrs["AXTitleUIElement"] = pw
    b, screen, ax, source, probe, clock, inp = mac(apps=apps)
    names = {e.name for e in table_of(b).values()}
    assert fm.SECRET not in names and ax.values_read("pw") == []
    chat_label = apps[fm.CHAT].kids[0].kids[0]              # another app's element as the label: not read either
    fname.attrs["AXTitleUIElement"] = chat_label
    assert "Send to Bob" not in {e.name for e in table_of(b).values()}


# ===================================================================== C12 #8: a tap that cannot hear the keyboard
def test_c12_8_the_tap_must_hear_the_keyboard_and_a_lost_tap_is_a_stop(monkeypatch):
    import sys
    from test_v2_c12 import _Struct, fake_quartz
    log: list = []
    q = fake_quartz(log)
    monkeypatch.setitem(sys.modules, "Quartz", q)
    import os
    q.CGGetEventTapList = lambda n, a, b: (0, [_Struct(tappingProcess=os.getpid(), options=q.kCGEventTapOptionListenOnly,
                                                     eventsOfInterest=1 << lm.EV_MOVED, enabled=True)], 1)
    with pytest.raises(lm.LocalError, match="does not hear the keyboard"):
        lm.TapSource(grants=fm.FakeGrants()).start(lambda e: None, lambda why: None)
    del q.CGGetEventTapList
    with pytest.raises(lm.LocalError, match="cannot list its event taps"):
        lm.TapSource(grants=fm.FakeGrants()).start(lambda e: None, lambda why: None)
    q = fake_quartz(log)
    monkeypatch.setitem(sys.modules, "Quartz", q)
    died: list = []
    src = lm.TapSource(grants=fm.FakeGrants())
    src.start(lambda e: None, died.append)
    q.tap_enabled = False                                   # macOS disabled it and it stays off
    q.taps[-1]["callback"](None, lm.EV_TAP_DISABLED_USER, {}, None)
    src._thread.join(2)
    assert died and "could not be enabled again" in died[0]


@pytest.mark.parametrize("on", [True, None])
def test_c12_8_secure_event_input_on_or_unknown_stops_every_action(on):
    b, screen, ax, source, probe, clock, inp = mac(drive=True)
    ok = by_name(b, "OK")
    b.secure.value = on
    r = b.act(ok, "press")
    assert not r.ok and "Secure Event Input" in r.error and ax.log["performed"] == []
    assert not b.post([ev.Text("x")]).ok and inp.typed() == 0
    b.secure.value = False
    assert b.act(ok, "press").ok


# ===================================================================== C12 #10: one transform for frame and table
def test_c12_10_a_capture_at_another_scale_than_the_display_is_refused():
    b, screen, ax, source, probe, clock, inp = mac()
    real = screen.pixel_size
    screen.pixel_size = lambda: (fm.W_PT, fm.H_PT)          # the grab comes back at nominal size …
    grab = screen.grab
    screen.pixel_size = real                                 # … while the display has 2 pixels a point

    def nominal(ids, pid):
        screen.pixel_size = lambda: (fm.W_PT, fm.H_PT)
        try:
            return grab(ids, pid)
        finally:
            screen.pixel_size = real
    screen.grab = nominal
    r = b.capture(5.0)
    assert not r.ok and "the display is 1280x800" in r.error
    screen.grab = grab
    f = b.capture(5.0).value
    ok = by_name(b, "OK")
    assert (f.width, f.height) == (1280, 800) and b.scale == 2 and ok.rect[1] == 260 * fm.SCALE


# ===================================================================== C12 #11: a permission check that is not there
def test_c12_11_a_missing_permission_check_is_no_grant(monkeypatch):
    import sys
    import types
    q = types.ModuleType("Quartz")
    monkeypatch.setitem(sys.modules, "Quartz", q)
    g = lm.Grants()
    assert g.screen_recording() is False and g.input_monitoring() is False
    assert {p.name for p in lm.missing_permissions(type("G", (), {
        "accessibility": lambda self: True, "screen_recording": g.screen_recording,
        "input_monitoring": g.input_monitoring})())} == {"screen-recording", "input-monitoring"}


# ===================================================================== the C4 builder's two patterns in local.py
def test_after_the_focus_moves_the_element_is_read_again_before_text_goes_in():
    b, screen, bus, source, *_ = x11(drive=True)
    name = by_name(b, "File name")
    real = bus.grab_focus

    def grab_focus(obj):                           # focusing it swaps the entry for another (a search box)
        ok = real(obj)
        bus.tree["nodes"]["name"]["name"] = "Search the web"
        return ok
    bus.grab_focus = grab_focus
    r = b.act(name, "type", "notes")
    assert not r.ok and r.code == "changed" and bus.log["insert"] == [] and screen.s["typed"] == ""


def test_keys_go_in_only_when_the_focused_field_is_the_element_judged():
    tree = fl.two_apps()
    tree["nodes"]["name"]["interfaces"] = ["Component", "Text"]        # no EditableText: keys are the only way
    b, screen, bus, *_ = x11(drive=True, tree=tree)                    # the terminal keeps the focus
    r = b.act(by_name(b, "File name"), "type", "notes")
    assert not r.ok and "not element" in r.error and screen.s["typed"] == ""


@pytest.mark.parametrize("platform", ["x11", "mac"])
def test_a_lost_answer_from_an_accessibility_action_is_never_done_again_another_way(platform):
    if platform == "x11":
        b, screen, bus, *_ = x11(drive=True)
        el = by_name(b, "New")

        def lost(obj, index):
            bus.log["acted"].append([obj, "click"])          # it ran, and then its answer was lost
            raise TimeoutError("the app did not answer")
        bus.do_action = lost
        r = b.act(el, "press")
        events = [e for e in screen.s["events"] if e[0] == "button"]
    else:
        b, screen, ax, source, probe, clock, inp = mac(drive=True)
        el = by_name(b, "OK")
        ax.perform = lambda e, action: (_ for _ in ()).throw(lm.Unsure("no answer within 1.5 s"))
        r = b.act(el, "press")
        events = [e for e in inp.events if e[0] == "button"]
    assert not r.ok and "may or may not have happened" in r.error and "read the screen again" in r.error
    assert events == []                                       # never a click after it


def test_the_mac_ax_layer_reads_a_timeout_as_unsure():
    class A:
        def AXUIElementPerformAction(self, el, action):
            return lm.AX_CANNOT_COMPLETE

        def AXUIElementSetAttributeValue(self, el, name, value):
            return -25205                                     # refused outright: just False

    ax = lm.MacAX(A())
    with pytest.raises(lm.Unsure):
        ax.perform("el", "AXPress")
    assert ax.set("el", "AXFocused", True) is False


@pytest.mark.parametrize("platform", [x11, mac])
@pytest.mark.parametrize("room", [False, True])
def test_hold_needs_a_blank_spot_inside_the_bound_window(platform, room):
    # The nearest blank pixels are outside the window. Only the optional bottom strip is safe.
    if platform is x11:
        tree = fl.two_apps()
        tree["nodes"]["edframe"]["children"] = ["new"]
        rect = (0, 0, 800, 500 if room else 600)
        tree["nodes"]["new"] = node("push button", "Send", rect, interfaces=("Component", "Action"),
                                     actions=["click"])
        b, screen, *_ = x11(drive=True, tree=tree)
        events = screen.s["events"]
        point = "590 100"
    else:
        apps = fm.textedit()
        win = apps[fm.EDIT].kids[0]
        rect = (0, 22, 400, 250 if room else 300)
        win.kids = [fm.n("send", "AXButton", "Send", rect, actions=["AXPress"], AXEnabled=True)]
        b, *_, inp = mac(drive=True, apps=apps)
        events = inp.events
        point = "580 200"  # Retina pixels
    frame = b.capture(5.0).value
    turn = c.parse(f"move {point}\nhold mouse\nrelease mouse", coords="pixels",
                   size=(frame.width, frame.height), elements=table_of(b))
    assert turn.ok, turn.reasons()
    asked = []

    def approve_hold_only(summary):
        asked.append(summary)
        return len(asked) == 1

    out = Driver(b, ApprovalPolicy("ask"), ask_human=approve_hold_only).run(turn.runnable, frame.mapping)
    buttons = [e[2] for e in events if e[0] == "button"]
    if room:
        assert statuses(out) == ["done", "done", "refused"] and len(asked) == 2
        assert buttons == [True, False]
        x, y = b._pointer()
        assert b.view().allows(x, y) and y >= rect[1] + rect[3]
    else:
        assert statuses(out) == ["done", "refused", "skipped"]
        assert "let go" in out.turn.lines[1].detail
        assert not asked and not buttons


@pytest.mark.parametrize("platform", [x11, mac])
def test_focus_moves_to_password_after_first_printable_character(platform, monkeypatch):
    if platform is x11:
        tree = fl.two_apps()
        nodes = tree["nodes"]
        nodes["pw"] = node("password text", "Password", (20, 200, 80, 30), role=40,
                           interfaces=("Component", "Text", "EditableText"))
        nodes["edframe"]["children"].append("pw")
        b, screen, *_ = x11(drive=True, tree=tree)
    else:
        apps = fm.textedit()
        fields = {n.id: n for n in apps[fm.EDIT].kids[0].kids}
        b, *_, inp = mac(drive=True, apps=apps)
    send = b._send

    def change_focus(piece):
        send(piece)
        if platform is x11:
            if "focused" in nodes["term"]["states"]:
                nodes["term"]["states"].remove("focused")
                nodes["pw"]["states"].append("focused")
        else:
            fields["text"].attrs["AXFocused"] = False
            fields["pw"].attrs["AXFocused"] = True

    monkeypatch.setattr(b, "_send", change_focus)
    out = drive(b, 'type "ab"')
    assert statuses(out) == ["refused"] and "password field" in out.turn.lines[0].detail
    assert (screen.s["typed"] == "a" if platform is x11 else inp.typed() == 1)
