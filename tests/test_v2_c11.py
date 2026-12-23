"""V2 C11: a person's own Linux desktop (X11), offline. The binding to one app (scout/computer/binding.py), the
person's input monitor (scout/computer/person.py) and the local backend (scout/computer/local_x11.py) on fakes of the
X session, the accessibility bus, the process table and the input source (tests/fake_local.py); the whole path
parse → driver → backend; the agent, the CLI flags and the doctor probe. No display, no bus, no real input."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

from fake_local import (CHAT, CHAT_RECT, CHAT_WIN, EDITOR, EDITOR_RECT, EDITOR_WIN, Clock, FakeProbe,
                        default_windows, local_backend, two_apps)
from scout.approvals import ApprovalPolicy
from scout.computer import binding as bnd
from scout.computer import commands as c
from scout.computer import gate as g
from scout.computer import local_x11 as lx
from scout.computer import person
from scout.computer.backend import Element
from scout.computer.capture import CaptureSettings, decode
from scout.computer.driver import Driver
from scout.computer.loop import ComputerSession

ROOT = Path(__file__).resolve().parent.parent
W, H = 1280, 800


def pixel(png: bytes, x: int, y: int) -> tuple[int, int, int]:
    img = decode(png).image
    row = img.rows[y]
    return tuple(row[x * img.channels: x * img.channels + 3])


def table_of(b) -> dict[int, Element]:
    r = b.elements(5.0)
    assert r.ok, r.error
    return {e.id: e for e in r.value}


def by_name(b, name: str) -> Element:
    return next(e for e in table_of(b).values() if e.name == name)


def drive(b, text: str, *, mode: str = "auto", yes: bool = True):
    """One turn through the driver (C3) on the local backend (as C6 runs it)."""
    asked: list[str] = []
    denials: list[tuple] = []
    elements = table_of(b)
    frame = b.capture(5.0).value
    t = c.parse(text, coords="pixels", size=(frame.width, frame.height), elements=elements)
    assert t.ok, t.reasons()
    d = Driver(b, ApprovalPolicy(mode), sleep=lambda s: None, ask_human=lambda s: asked.append(s) or yes,
               on_denial=lambda gate, refused, url=None: denials.append((gate, refused)))
    out = d.run(t.runnable, frame.mapping)
    return out, asked, denials


def statuses(out) -> list[str]:
    return [r.status for r in out.turn.lines]


# ============================================================================================ binding (pure)
def test_the_view_shows_only_the_apps_windows_minus_what_another_app_covers():
    probe = FakeProbe()
    b = bnd.Binding("Gedit", bnd.ProcessId(EDITOR, "5000"), "app")
    v = bnd.view(b, default_windows(), EDITOR_WIN, probe, (0, 0, W, H))
    assert v.state == bnd.BOUND and v.acting and v.front
    assert bnd.contains(v.keep, 100, 100) and bnd.contains(v.keep, 700, 500)       # the editor, uncovered
    assert not bnd.contains(v.keep, 700, 100)                                      # under the chat window
    assert not bnd.contains(v.keep, 900, 100) and not bnd.contains(v.keep, 1000, 700)   # the chat, the desktop
    assert v.allows(100, 100) and not v.allows(700, 100)
    assert [w.id for w in v.windows] == [EDITOR_WIN]                               # never the chat's window
    # a window whose owner is unknown, stacked above, is blacked out too (fail closed)
    unknown = default_windows() + [bnd.Window(33, None, (0, 0, 50, 50))]
    assert not bnd.contains(bnd.view(b, unknown, EDITOR_WIN, probe, (0, 0, W, H)).keep, 10, 10)


@pytest.mark.parametrize("change, state", [
    ("reused-pid", bnd.GONE), ("gone", bnd.GONE), ("other-front", bnd.NOT_FRONT), ("no-front", bnd.NOT_FRONT),
    ("minimised", bnd.NO_WINDOW), ("closed", bnd.NO_WINDOW), ("probe-error", bnd.GONE)])
def test_the_binding_fails_closed(change, state):
    probe = FakeProbe()
    windows, front = default_windows(), EDITOR_WIN
    if change == "reused-pid":
        probe.started[EDITOR] = "9999"                     # the same pid, another process now
    elif change == "gone":
        del probe.started[EDITOR]
    elif change == "other-front":
        front = CHAT_WIN
    elif change == "no-front":
        front = None
    elif change == "minimised":
        windows = [bnd.Window(EDITOR_WIN, EDITOR, EDITOR_RECT, False, "Gedit")] + windows[1:]
    elif change == "closed":
        windows = windows[1:]
    elif change == "probe-error":
        probe.start_time = lambda pid: (_ for _ in ()).throw(OSError("no /proc"))
    b = bnd.Binding("Gedit", bnd.ProcessId(EDITOR, "5000"), "app")
    v = bnd.view(b, windows, front, probe, (0, 0, W, H))
    assert v.state == state and not v.acting and not v.allows(100, 100)
    assert v.reason and v.fix


def test_rectangle_subtraction_covers_exactly_what_is_left():
    r = (0, 0, 100, 100)
    pieces = bnd.subtract(r, (25, 25, 50, 50))
    assert sum(w * h for *_, w, h in pieces) == 100 * 100 - 50 * 50
    assert all(bnd.intersect(a, b) is None for i, a in enumerate(pieces) for b in pieces[i + 1:])
    assert bnd.subtract(r, (200, 200, 5, 5)) == [r] and bnd.subtract(r, (-5, -5, 200, 200)) == []
    out = bnd.mask_rgb(bytes([9]) * (4 * 3 * 3), 4, 3, [(1, 1, 2, 1)])
    assert out[(1 * 4 + 1) * 3: (1 * 4 + 3) * 3] == bytes([9]) * 6 and out.count(0) == len(out) - 6


def test_choosing_the_app_by_name_prefers_the_one_in_front_and_refuses_what_is_unclear():
    probe = FakeProbe({EDITOR: "5000", CHAT: "6000", 300: "7000"})

    def req(app, windows=None, front=EDITOR_WIN, own=frozenset()):
        return bnd.Request(app, windows if windows is not None else default_windows(), front, probe, own)
    got = bnd.choose(req("gedit"))
    assert isinstance(got, bnd.Binding) and got.process == bnd.ProcessId(EDITOR, "5000") and got.how == "app"
    assert bnd.choose(req("GEDIT")).process.pid == EDITOR                    # compared as the person writes it
    assert "no window of 'mail'" in bnd.choose(req("mail"))
    two = default_windows() + [bnd.Window(44, 300, (0, 0, 100, 100), True, "Gedit")]
    assert "2 processes" in bnd.choose(req("gedit", two, front=CHAT_WIN))
    assert bnd.choose(req("gedit", two, front=44)).process.pid == 300        # the one in front decides
    assert "terminal Scout runs in" in bnd.choose(req("gedit", own=frozenset({EDITOR})))
    no_time = FakeProbe({CHAT: "6000"})
    assert "start time" in bnd.choose(bnd.Request("gedit", default_windows(), EDITOR_WIN, no_time))


def test_choosing_the_window_in_front_asks_the_person():
    probe = FakeProbe()
    asked = []
    r = bnd.Request(None, default_windows(), EDITOR_WIN, probe, frozenset(), lambda s: asked.append(s) or True)
    got = bnd.choose(r)
    assert isinstance(got, bnd.Binding) and got.how == "front" and got.process.pid == EDITOR
    assert len(asked) == 1 and "Gedit (pid 100)" in asked[0] and "only there" in asked[0]
    no = bnd.Request(None, default_windows(), EDITOR_WIN, probe, frozenset(), lambda s: False)
    assert "did not confirm" in bnd.choose(no)
    assert "no window is in front" in bnd.choose(bnd.Request(None, default_windows(), None, probe))
    # the terminal Scout runs in is in front: never offered
    asked.clear()
    mine = bnd.Request(None, default_windows(), EDITOR_WIN, probe, frozenset({EDITOR}),
                       lambda s: asked.append(s) or True)
    assert "terminal Scout runs in" in bnd.choose(mine) and not asked


def test_the_bind_way_table_is_well_formed():
    names = [w.name for w in bnd.BIND_WAYS]
    assert names == ["app", "front"] and all(w.meaning and callable(w.choose) for w in bnd.BIND_WAYS)
    assert set(bnd.STATES) == {bnd.BOUND, bnd.NOT_FRONT, bnd.NO_WINDOW, bnd.GONE}
    assert [s for s in bnd.STATES.values() if s.acting] == [bnd.STATES[bnd.BOUND]]


# ============================================================================================ the local backend
def test_connect_binds_and_the_backend_is_never_disposable():
    b, *_ = local_backend()
    r = b.connect()
    assert r.ok and r.value == {"app": "Gedit", "pid": EDITOR, "bound_by": "app", "drive": False}
    assert b.disposable is False and b.platform == "linux"
    assert "Gedit (pid 100)" in b.describe() and "Elements only" in b.describe()


def test_connect_refuses_without_an_app_or_without_the_input_monitor():
    b, *_ = local_backend(app="mail")
    r = b.connect()
    assert not r.ok and "not bound" in r.error and "no window of 'mail'" in r.error
    b, *_ = local_backend(app=None, ask=lambda s: False)
    assert "did not confirm" in b.connect().error
    b, *_ = local_backend(source_fail="no XInput2 here")
    r = b.connect()
    assert not r.ok and "input monitor could not start" in r.error and "never acts on your own desktop" in r.error


def test_the_frame_shows_only_the_bound_apps_windows():
    b, screen, *_ = local_backend()
    assert b.connect().ok
    f = b.capture(5.0).value
    assert (f.width, f.height) == (W, H)
    lit = pixel(f.png, 100, 100)
    assert lit != (0, 0, 0)                                            # the editor
    assert pixel(f.png, 700, 100) == (0, 0, 0)                         # covered by the chat window
    assert pixel(f.png, 900, 100) == (0, 0, 0)                         # the chat window itself
    assert pixel(f.png, 1000, 700) == (0, 0, 0)                        # the desktop around it
    # the app gone: an all-black frame (never the rest of the screen)
    b.probe.started[EDITOR] = "reused"
    f = b.capture(5.0).value
    assert pixel(f.png, 100, 100) == (0, 0, 0)


def test_the_frame_is_black_when_the_windows_move_during_the_grab():
    b, screen, *_ = local_backend()
    assert b.connect().ok
    real_grab = screen.grab

    def moving():
        out = real_grab()
        screen.wins = [bnd.Window(EDITOR_WIN, EDITOR, (0, 0, 400, 300), True, "Gedit")] + screen.wins[1:]
        return out
    screen.grab = moving
    assert pixel(b.capture(5.0).value.png, 100, 100) == (0, 0, 0)


def test_the_element_table_lists_only_the_bound_app_on_what_the_frame_shows():
    b, *_ = local_backend()
    assert b.connect().ok
    names = {e.name for e in table_of(b).values()}
    assert {"New", "File name", "Terminal"} <= names
    assert "Save" not in names                                        # the editor's, but under the chat window
    assert not names & {"Send to Bob", "Message", "Secret chat with Bob"}   # the other app's, never
    assert "hello Bob" not in json.dumps([e.value for e in table_of(b).values()])


def test_windows_reports_only_the_bound_app():
    b, screen, *_ = local_backend()
    assert b.connect().ok
    got = b.windows().value
    assert got == [{"title": "notes.txt - gedit", "app": "Gedit", "focused": True, "rect": list(EDITOR_RECT)}]
    screen.front_id = CHAT_WIN
    got = b.windows().value
    assert got[0]["focused"] is False and "Secret chat" not in json.dumps(got)


def test_elements_only_without_scout_computer_drive():
    b, screen, bus, *_ = local_backend(drive=False)
    assert b.connect().ok
    out, asked, _ = drive(b, f"press #{by_name(b, 'New').id}")
    assert statuses(out) == ["done"] and bus.log["acted"] == [["new", "click"]] and screen.s["events"] == []
    out, *_ = drive(b, f'type #{by_name(b, "File name").id} "notes"')
    assert statuses(out) == ["done"] and bus.log["insert"] == [["name", 5]] and screen.s["events"] == []
    for line in ("click 50 40", "press enter", 'type "hello"', "scroll 50 40 0 -3", "move 50 40"):
        out, *_ = drive(b, line)
        assert statuses(out) == ["refused"], line
        assert "SCOUT_COMPUTER_DRIVE=yes" in out.turn.lines[0].detail, line
    out, *_ = drive(b, f"press #{by_name(b, 'Odd').id}")            # no accessible action: never the pointer
    assert statuses(out) == ["failed"] and "SCOUT_COMPUTER_DRIVE=yes" in out.turn.lines[0].detail
    assert screen.s["events"] == []                                  # not one real event was posted


def test_drive_mode_posts_real_events_only_inside_the_bound_app():
    b, screen, *_ = local_backend(drive=True)
    assert b.connect().ok
    out, *_ = drive(b, "click 50 40")
    assert statuses(out) == ["done"] and ["button", 1, True] in screen.s["events"]
    before = len(screen.s["events"])
    for line in ("click 700 100", "click 900 100", "click 1000 700"):    # covered, another app, the desktop
        out, *_ = drive(b, line)
        assert statuses(out) == ["refused"] and "outside Gedit's windows" in out.turn.lines[0].detail, line
    assert not any(e[0] == "button" for e in screen.s["events"][before:])
    # a press of an element without an accessible action clicks it, inside the app
    out, *_ = drive(b, f"press #{by_name(b, 'Odd').id}")
    assert statuses(out) == ["done"] and screen.s["pointer"] == [60, 115]


@pytest.mark.parametrize("change", ["gone", "reused-pid", "other-front", "closed"])
def test_every_acting_line_is_refused_while_the_app_is_gone_or_not_in_front(change):
    b, screen, bus, _, probe, _ = local_backend(drive=True)
    assert b.connect().ok
    new = by_name(b, "New")
    elements = table_of(b)
    frame = b.capture(5.0).value
    if change == "gone":
        del probe.started[EDITOR]
    elif change == "reused-pid":
        probe.started[EDITOR] = "9999"
    elif change == "other-front":
        screen.front_id = CHAT_WIN
    elif change == "closed":
        screen.wins = screen.wins[1:]
    for line in (f"press #{new.id}", "click 50 40", "press enter", f'type #{new.id + 1} "x"'):
        t = c.parse(line, coords="pixels", size=(W, H), elements=elements)
        out = Driver(b, ApprovalPolicy("auto"), sleep=lambda s: None).run(t.runnable, frame.mapping)
        assert statuses(out) in (["refused"], ["failed"]), (change, line)
    assert bus.log["acted"] == [] and bus.log["insert"] == [] and screen.s["events"] == []
    assert not b.open("gedit", "app").ok
    if change == "other-front":                                      # back in front: Scout goes on
        screen.front_id = EDITOR_WIN
        out, *_ = drive(b, f"press #{new.id}")
        assert statuses(out) == ["done"] and bus.log["acted"] == [["new", "click"]]


def test_open_is_refused_on_your_own_desktop():
    b, *_ = local_backend(drive=True)
    assert b.connect().ok
    for target, what in (("https://example.org/", "url"), ("gedit", "app"), ("downloads", "folder")):
        r = b.open(target, what)
        assert not r.ok and "open is refused on your own desktop" in r.error


def test_scout_lets_go_only_of_what_it_pressed_itself():
    b, screen, *_ = local_backend(drive=True)
    assert b.connect().ok
    screen.s["keys"]["65505"] = "Shift_L"                              # the person holds Shift
    screen._save()
    from scout.computer import events as ev
    assert b.post([ev.MouseMove(50, 40), ev.KeyDown("ctrl"), ev.MouseDown("left")]).value is None
    assert sorted(b.held().value) == ["ctrl", "mouse_left"]
    assert sorted(b.release_all().value) == ["ctrl", "mouse_left"]
    assert screen.s["keys"] == {"65505": "Shift_L"} and screen.s["buttons"] == []
    assert b.held().value == []


# ============================================================================================ the person comes first
def test_the_monitor_pauses_on_the_persons_input_and_ignores_scouts_own():
    clock = Clock()
    paused, stopped = [], []
    m = person.PersonMonitor(clock=clock, on_pause=lambda: paused.append(1), on_stop=stopped.append)
    assert m.feed(person.InputEvent("key_down", clock(), own=True)) == person.IGNORE
    assert m.feed(person.InputEvent("move", clock(), own=True)) == person.IGNORE and not m.paused
    assert m.feed(person.InputEvent("key_up", clock())) == person.IGNORE and not m.paused
    assert m.feed(person.InputEvent("move", clock())) == person.IGNORE            # one stray move
    assert m.feed(person.InputEvent("move", clock() + 0.1)) == person.IGNORE
    assert m.feed(person.InputEvent("move", clock() + 0.2)) == person.PAUSE      # three in 0.25 s
    assert m.paused and paused == [1] and "using the computer" in m.pause_reason()
    clock.advance(person.IDLE_SECONDS - 0.1)
    assert m.paused
    clock.advance(0.5)
    assert not m.paused and m.pause_reason() is None
    for kind in ("key_down", "button_down", "scroll"):
        assert m.feed(person.InputEvent(kind, clock())) == person.PAUSE
    assert m.own == 2 and not stopped


def test_escape_twice_stops_and_a_dead_source_stops():
    clock = Clock()
    stopped = []
    m = person.PersonMonitor(clock=clock, on_stop=stopped.append)
    assert m.feed(person.InputEvent("key_down", clock(), escape=True)) == person.PAUSE
    clock.advance(person.ESC_SECONDS + 0.5)
    assert m.feed(person.InputEvent("key_down", clock(), escape=True)) == person.PAUSE      # too far apart
    clock.advance(0.3)
    assert m.feed(person.InputEvent("key_down", clock(), escape=True)) == person.STOP
    assert stopped == [f"Escape pressed twice within {person.ESC_SECONDS:g} s"] and m.stopped
    assert "stopped from the keyboard" in m.pause_reason()
    assert m.feed(person.InputEvent("key_down", clock(), escape=True, own=True)) == person.IGNORE
    m2 = person.PersonMonitor(clock=clock, on_stop=stopped.append)
    m2.feed(person.InputEvent("key_down", clock(), escape=True, own=True))   # Scout's own Esc never counts
    assert m2.feed(person.InputEvent("key_down", clock(), escape=True, own=True)) == person.IGNORE
    m2.died("the X connection ended")
    assert "input monitor stopped" in stopped[-1]
    m3 = person.PersonMonitor(clock=clock, on_stop=stopped.append)
    m3.close()
    m3.died("closed on purpose")
    assert m3.stopped is None


def test_raw_xinput2_events_from_the_xtest_device_are_scouts_own():
    esc, xtest = frozenset({9}), frozenset({4, 5})
    key = lx.from_raw(lx.XI_RAW_KEY_PRESS, 9, 3, esc, xtest, 1.0)
    assert (key.kind, key.escape, key.own) == ("key_down", True, False)
    assert lx.from_raw(lx.XI_RAW_KEY_PRESS, 9, 5, esc, xtest, 1.0).own
    assert lx.from_raw(lx.XI_RAW_KEY_PRESS, 38, 3, esc, xtest, 1.0).escape is False
    assert lx.from_raw(lx.XI_RAW_BUTTON_PRESS, 4, 3, esc, xtest, 1.0).kind == "scroll"
    assert lx.from_raw(lx.XI_RAW_BUTTON_RELEASE, 5, 3, esc, xtest, 1.0) is None
    assert lx.from_raw(lx.XI_RAW_BUTTON_PRESS, 1, 3, esc, xtest, 1.0).kind == "button_down"
    assert lx.from_raw(lx.XI_RAW_MOTION, 0, 4, esc, xtest, 1.0).own
    assert lx.from_raw(99, 0, 3, esc, xtest, 1.0) is None
    assert lx.is_xtest_device("Virtual core XTEST pointer") and not lx.is_xtest_device("Logitech USB Mouse")


def test_the_persons_input_pauses_the_backend_lets_go_and_idle_resumes():
    b, screen, bus, source, _, clock = local_backend(drive=True)
    assert b.connect().ok
    from scout.computer import events as ev
    assert b.post([ev.MouseMove(50, 40), ev.KeyDown("ctrl")]).value is None        # Scout holds ctrl
    assert b.monitor.own >= 2 and not b.monitor.paused                             # its own events: no pause
    assert source.person("button_down") == person.PAUSE
    assert b.held().value == [] and "65507" not in screen.s["keys"]                # let go at once
    out, *_ = drive(b, f"press #{by_name(b, 'New').id}")
    assert statuses(out) == ["refused"] and "using the computer" in out.turn.lines[0].detail
    assert bus.log["acted"] == []
    clock.advance(person.IDLE_SECONDS + 0.1)                                       # idle long enough
    out, *_ = drive(b, f"press #{by_name(b, 'New').id}")
    assert statuses(out) == ["done"] and bus.log["acted"] == [["new", "click"]]


def test_the_persons_input_cuts_typing_short_at_once():
    b, screen, bus, source, _, clock = local_backend(drive=True)
    assert b.connect().ok
    from scout.computer import events as ev
    typed = []
    real_key = screen.key

    def key(sym, press):                     # the person touches a key after Scout's third character
        real_key(sym, press)
        if press:
            typed.append(sym)
            if len(typed) == 3:
                source.person("key_down")
    screen.key = key
    r = b.post([ev.MouseMove(50, 40), ev.Text("abcdefgh")])
    assert not r.ok and "using the computer" in r.error
    assert screen.s["typed"] == "abc" and b.held().value == []


def test_escape_twice_stops_the_run_through_c10_and_lets_go(tmp_path):
    from scout import stop as stopping
    folder = tmp_path / "task"
    folder.mkdir()
    watch = stopping.Watcher(folder)
    halted = []
    watch.on_stop(lambda req: halted.append(req))

    def on_stop(reason):
        watch.trigger(stopping.Request(who=person.WHO, at=1.0, reason=reason), "person-keys")
    b, screen, bus, source, _, clock = local_backend(drive=True, on_stop=on_stop)
    assert b.connect().ok
    from scout.computer import events as ev
    assert b.post([ev.MouseMove(50, 40), ev.KeyDown("shift")]).value is None
    source.person("key_down", escape=True)
    clock.advance(0.2)
    source.person("key_down", escape=True)
    assert watch.request is not None and watch.request.who == person.WHO and watch.where == "person-keys"
    assert halted and b.held().value == [] and screen.s["keys"] == {}
    assert watch.check("tool") is watch.request
    out, *_ = drive(b, f"press #{by_name(b, 'New').id}")
    assert statuses(out) == ["refused"] and "stopped from the keyboard" in out.turn.lines[0].detail


def test_a_turn_waits_for_the_person_and_then_runs_nothing_written_for_the_old_screen():
    b, screen, bus, source, _, clock = local_backend(drive=False)
    assert b.connect().ok
    s = ComputerSession(b, llm=None, policy=ApprovalPolicy("auto"), coords="pixels",
                        settings=CaptureSettings(quiet_ms=0, settle_ms=0), clock=lambda: 0.0, sleep=lambda x: None)
    s.open()
    new = next(e for e in s.last.listed.values() if e.name == "New")
    source.person("key_down")
    waits = []
    real = b.wait_for_person

    def wait(seconds, stop=None):
        waits.append(seconds)
        return real(seconds, stop)
    b.wait_for_person = wait
    t = s.act(f"press #{new.id}")
    assert waits == [person.WAIT_SECONDS] and not t.ok
    assert "Nothing ran" in t.result["note"] and "idle now" in t.result["note"] and bus.log["acted"] == []
    assert "elements" in t.result and t.record["person"] is True
    t = s.act(f"press #{new.id}")                                   # idle: the turn runs
    assert t.ok and bus.log["acted"] == [["new", "click"]]
    # still working after the wait: nothing runs, and it says so
    source.person("key_down")

    def busy(seconds, stop=None):
        return False
    b.wait_for_person = busy
    t = s.act(f"press #{new.id}")
    assert "still working" in t.result["note"] and bus.log["acted"] == [["new", "click"]]


def test_the_whole_path_parse_driver_backend_on_the_bound_app():
    """computer_act's loop (C6) over the local backend: the listing holds only the bound app, the frame is masked,
    a press goes through the gate and the backend to an accessibility action, the window named is the app's."""
    b, screen, bus, *_ = local_backend(drive=False)
    assert b.connect().ok
    s = ComputerSession(b, llm=None, policy=ApprovalPolicy("auto"), coords="pixels",
                        settings=CaptureSettings(quiet_ms=0, settle_ms=0), clock=lambda: 0.0, sleep=lambda x: None)
    first = s.open()
    assert "Send to Bob" not in first.result["elements"] and '"New"' in first.result["elements"]
    assert "Secret chat" not in json.dumps(first.result) and "notes.txt - gedit" in first.result["window"]
    new = next(e for e in s.last.listed.values() if e.name == "New")
    t = s.act(f"press #{new.id}")
    assert t.ok and bus.log["acted"] == [["new", "click"]]
    assert t.record["app"] == "Gedit"


@pytest.mark.parametrize("unknown", ["press up", "press ctrl+r"])
def test_an_unchecked_command_asks_the_person_on_this_backend(unknown):
    b, screen, *_ = local_backend(drive=True)
    assert b.connect().ok
    for mode, yes, want in (("auto", True, "done"), ("auto", False, "refused"), ("deny", True, "refused")):
        out, asked, _ = drive(b, f'type "git"\n{unknown}\npress enter', mode=mode, yes=yes)
        assert statuses(out) == ["done", "done", want], (mode, statuses(out))
        assert out.rulings[-1].verdict.rule == "unchecked-command"
        assert bool(asked) is (mode != "deny")


@pytest.mark.parametrize("line", ["rm -rf src", "git reset --hard HEAD~3", "shutdown -h now"])
def test_a_destructive_command_asks_the_person_on_this_backend(line):
    b, screen, *_ = local_backend(drive=True)
    assert b.connect().ok
    out, asked, _ = drive(b, f'type "{line}"\npress enter', mode="auto", yes=False)
    assert statuses(out) == ["done", "refused"] and out.rulings[-1].verdict.rule == "destructive-command"
    assert asked and "\n" not in screen.s["typed"]


# ============================================================================================ settings and checks
def test_scout_computer_drive_is_yes_or_no():
    assert lx.drive_enabled({}) is False and lx.drive_enabled({"SCOUT_COMPUTER_DRIVE": "no"}) is False
    assert lx.drive_enabled({"SCOUT_COMPUTER_DRIVE": " YES "}) is True
    with pytest.raises(ValueError, match="Fix: set it to yes or no"):
        lx.drive_enabled({"SCOUT_COMPUTER_DRIVE": "sure"})


@pytest.mark.parametrize("env, platform, says", [
    ({"DISPLAY": ":0"}, "darwin", "this machine is darwin"),
    ({"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"}, "linux", "C13"),
    ({"DISPLAY": ":0", "XDG_SESSION_TYPE": "wayland"}, "linux", "Wayland"),
    ({}, "linux", "DISPLAY is not set"),
])
def test_the_session_must_be_x11_on_linux(env, platform, says):
    problem = lx.session_problem(env, platform)
    assert problem is not None and says in str(problem) and problem.fix
    assert lx.session_problem({"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"}, "linux") is None


def test_missing_libraries_name_the_debian_packages(monkeypatch):
    monkeypatch.setitem(sys.modules, "Xlib", None)
    with pytest.raises(lx.LocalError) as e:
        lx.X11Local.open()
    assert "python3-xlib" in e.value.fix and "--system-site-packages" in e.value.fix
    monkeypatch.setitem(sys.modules, "gi", None)
    with pytest.raises(lx.LocalError) as e:
        lx.AtspiLocal.open()
    assert "gir1.2-atspi-2.0" in e.value.fix and "at-spi2-core" in e.value.fix
    b = lx.LocalX11Backend(app="gedit", environ={"DISPLAY": ":0"}, platform="linux", drive=False)
    r = b.connect()
    assert not r.ok and "python3-xlib" in r.error


def test_the_start_time_comes_from_proc(tmp_path):
    (tmp_path / "42").mkdir()
    fields = ["S", "7"] + ["0"] * 17 + ["123456"] + ["0"] * 10           # field 22 is the start time
    (tmp_path / "42" / "stat").write_text("42 (my (odd) app) " + " ".join(fields))
    p = lx.ProcProbe(tmp_path)
    assert p.start_time(42) == "123456" and p.parent(42) == 7 and p.start_time(43) is None
    (tmp_path / "7").mkdir()
    (tmp_path / "7" / "stat").write_text("7 (bash) S 1 " + " ".join(["0"] * 30))
    assert lx.ancestors(p, 42) == frozenset({42, 7})


def test_preflight_and_the_doctor_probe(monkeypatch):
    from scout import doctor
    from scout.computer import local
    monkeypatch.setattr(local, "current_platform", lambda: "linux")      # C12: the checks are picked by platform
    ctx = doctor.Context(desktop="vm")
    assert doctor._p_local_desktop(ctx).status == doctor.SKIP
    x11 = {"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"}

    class Screen:
        def size(self):
            return (W, H)

    class Bus:
        def apps(self):
            return [1, 2]

    class Source:
        def start(self, push, died):
            pass

        def stop(self):
            pass
    checks = lx.preflight(x11, "linux", open_screen=Screen, open_bus=Bus, open_source=Source)
    assert [k.name for k in checks] == ["x11-session", "x11-display", "accessibility", "input-monitor", "drive"]
    assert all(k.ok for k in checks)

    def no_bus():
        raise lx.LocalError("no accessibility bus", "install at-spi2-core")
    checks = lx.preflight(x11, "linux", open_screen=Screen, open_bus=no_bus, open_source=Source)
    assert [k.name for k in checks][-1] == "accessibility" and not checks[-1].ok
    monkeypatch.setattr(lx, "preflight", lambda: [lx.Check("x11-session", False, "this is a Wayland session (C13)",
                                                           "log in to an X11 session")])
    r = doctor._p_local_desktop(doctor.Context(desktop="local"))
    assert r.status == doctor.FAIL and "Wayland" in r.detail and r.fix
    monkeypatch.setenv("SCOUT_DESKTOP", "local")
    assert doctor._p_local_desktop(doctor.Context()).status == doctor.FAIL
    assert any(p.name == "local-desktop" and p.startup == "note" for p in doctor.PROBES)


def test_the_source_table():
    assert [s.name for s in person.SOURCES] == ["x11-xinput2", "quartz-tap"]     # C12 added macOS's tap
    assert person.source_for("linux").load() is lx.XInputSource
    with pytest.raises(LookupError, match="no source"):
        person.source_for("darwin")


# ============================================================================================ the agent and the CLI
from test_v2_c6_c8 import FAST, Model, _client, act, call, tool_results  # noqa: E402


def local_scout(script, *, app="gedit", yes=True, mode="auto", backend_kw=None, monkeypatch=None, **kw):
    from scout.agent import Scout
    from scout.resilience import RetryPolicy
    from scout.task import TaskRecord
    made = {}
    real = lx.LocalX11Backend

    def factory(**given):
        b, screen, bus, source, probe, clock = local_backend(**{**(backend_kw or {}), "app": given["app"],
                                                                "ask": given["ask"], "on_stop": given["on_stop"]},
                                                             cls=real)
        made.update(backend=b, screen=screen, bus=bus, source=source, probe=probe, clock=clock)
        return b
    monkeypatch.setattr(lx, "LocalX11Backend", factory)
    from scout.computer import local
    monkeypatch.setattr(local, "current_platform", lambda: "linux")      # C12: the backend is picked by platform
    asked = []
    rec = TaskRecord.create("Make a new note in gedit", tor=False)
    rec.desktop, rec.app = "local", app
    model = Model(script)
    s = Scout(rec, llm=model, client_factory=_client, ask_approval=lambda q: asked.append(q) or yes,
              approvals=ApprovalPolicy(mode), verify=False,
              model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None), computer_options=FAST, **kw)
    return s, made, asked, model


def test_the_agent_opens_your_own_desktop_bound_to_the_app_and_acts_there(monkeypatch):
    script = [[call("desktop_open")], act("press #1"), [call("desktop_close")]]
    s, made, asked, model = local_scout(script, monkeypatch=monkeypatch)
    out = s.run()
    results = tool_results(out)
    opened = results[0]
    assert "error" not in opened, opened
    assert "bound to Gedit (pid 100)" in opened["note"] and "Elements only" in opened["note"]
    assert "Send to Bob" not in json.dumps(results) and "Secret chat" not in json.dumps(results)
    assert made["bus"].log["acted"] == [["new", "click"]]
    assert results[2].get("closed") is True and made["source"].stopped
    assert out.desktop == "local" and out.app == "gedit"
    saved = json.loads((out.dir / "task.json").read_text())
    assert saved["desktop"] == "local" and saved["app"] == "gedit"


def test_the_local_desktop_offers_its_own_desktop_open(monkeypatch):
    s, *_ = local_scout([], monkeypatch=monkeypatch)
    opened = next(t for t in s._offered() if t["function"]["name"] == "desktop_open")
    assert "person's own desktop" in opened["function"]["description"]
    assert opened["function"]["parameters"]["required"] == []


def test_the_window_in_front_is_confirmed_by_the_person_and_a_no_opens_nothing(monkeypatch):
    s, made, asked, _ = local_scout([[call("desktop_open")]], app=None, yes=False, monkeypatch=monkeypatch)
    out = s.run()
    opened = tool_results(out)[0]
    assert "could not use your own desktop" in opened["error"] and "did not confirm" in opened["error"]
    assert asked and "Bind to it?" in asked[0]
    assert s._desktop is None and s._computer is None                # never the vision tools there


def test_escape_twice_on_your_own_desktop_stops_the_task(monkeypatch):
    def esc_twice(messages):
        src = made["source"]
        src.person("key_down", escape=True)
        made["clock"].advance(0.1)
        src.person("key_down", escape=True)
        return act("press #1")
    script = [[call("desktop_open")], esc_twice]
    s, made, asked, _ = local_scout(script, monkeypatch=monkeypatch, backend_kw={"drive": True})
    out = s.run()
    assert out.status == "stopped" and out.pause_reason == "stopped"
    assert out.state["stopped"]["who"] == person.WHO and out.state["stopped"]["where"] == "person-keys"
    assert "Escape pressed twice" in out.state["stopped"]["reason"]
    assert made["bus"].log["acted"] == [] and made["source"].stopped


def test_cli_flags_for_the_local_desktop(monkeypatch, capsys):
    import scout.cli
    from scout.task import TaskRecord
    assert scout.cli.main(["run", "--no-tor", "--app", "gedit", "x"]) == 2
    assert "needs --desktop local" in capsys.readouterr().err
    monkeypatch.setenv("SCOUT_DESKTOP", "sideways")
    assert scout.cli.main(["run", "--no-tor", "x"]) == 2
    assert "SCOUT_DESKTOP" in capsys.readouterr().err
    monkeypatch.delenv("SCOUT_DESKTOP")
    rec = TaskRecord.create("x", tor=False)
    rec.desktop, rec.app = "local", "gedit"
    rec.status = "paused"
    rec.save()
    assert scout.cli.main(["resume", rec.id, "--desktop", "vm"]) == 2
    assert "the local desktop" in capsys.readouterr().err
    assert scout.cli.main(["resume", rec.id, "--app", "mail"]) == 2
    assert "the app gedit" in capsys.readouterr().err
    names = [f.field for f in scout.cli.FIXED_PER_TASK]
    assert "desktop" in names and "app" in names


def test_rule_16_and_the_extension_rows_are_documented():
    agents = (ROOT / "AGENTS.md").read_text()
    assert "Add a way to bind a session to an app" in agents and "Add a source of the person's input" in agents
    assert "SCOUT_COMPUTER_DRIVE" in agents and "scout/computer/local_x11.py" in agents
    assert "SCOUT_COMPUTER_DRIVE" in (ROOT / ".env.example").read_text()
    assert "scripts/local_desktop_check.py" in (ROOT / "docs" / "SETUP.md").read_text()


# ============================================================================================ the X11 OS layer (fake Xlib)
class _Prop:
    def __init__(self, value):
        self.value = value


class _XWin:
    """A python-xlib window, as far as X11Local reads one."""

    def __init__(self, wid, rect=(0, 0, 10, 10), *, viewable=True, props=None, cls=None, name="", children=()):
        self.id, self.rect, self.viewable = wid, rect, viewable
        self.props, self.cls, self.name, self.children = dict(props or {}), cls, name, list(children)
        self.parent = None
        for c_ in self.children:
            c_.parent = self

    def get_attributes(self):
        return type("A", (), {"map_state": 2 if self.viewable else 0})()

    def get_geometry(self):
        x, y, w, h = self.rect
        return type("G", (), {"x": x, "y": y, "width": w, "height": h, "border_width": 0})()

    def get_full_property(self, atom, kind):
        return _Prop(self.props[atom]) if atom in self.props else None

    def query_tree(self):
        return type("T", (), {"children": self.children, "parent": self.parent})()

    def get_wm_class(self):
        return self.cls

    def get_wm_name(self):
        return self.name


class _XDisplay:
    def __init__(self, res_pids=None, focus=None):
        self.res_pids = res_pids                # None: no X-Resource extension
        self.focus = focus

    def intern_atom(self, name):
        return name

    def has_extension(self, name):
        return self.res_pids is not None

    def res_query_client_ids(self, specs):
        wid = specs[0]["client"]
        pid = self.res_pids.get(wid)
        ids = [type("I", (), {"spec": type("S", (), {"mask": 2})(), "value": [pid]})()] if pid else []
        return type("R", (), {"ids": ids})()

    def get_input_focus(self):
        return type("F", (), {"focus": self.focus})()


def _x11(root, display):
    screen = type("S", (), {})()
    screen.X = type("X", (), {"IsViewable": 2, "AnyPropertyType": 0})
    screen.root, screen.d = root, display
    return lx.X11Local(screen)


def test_x11_windows_by_owner_bottom_to_top_with_the_one_in_front(monkeypatch):
    import types
    res = types.ModuleType("Xlib.ext.res")
    res.extname, res.LocalClientPIDMask = "X-Resource", 2
    monkeypatch.setitem(sys.modules, "Xlib", types.ModuleType("Xlib"))
    monkeypatch.setitem(sys.modules, "Xlib.ext", types.ModuleType("Xlib.ext"))
    monkeypatch.setitem(sys.modules, "Xlib.ext.res", res)
    sys.modules["Xlib.ext"].res = res
    editor_client = _XWin(501, (0, 0, 800, 600), props={"_NET_WM_PID": [EDITOR], "WM_STATE": [1],
                                                       "_NET_WM_NAME": "notes.txt - gedit"},
                          cls=("gedit", "Gedit"))
    frame = _XWin(500, (0, 0, 800, 620), children=[editor_client])        # the window manager's frame
    popup = _XWin(600, (40, 40, 100, 200))                                # the editor's menu: no _NET_WM_PID
    hidden = _XWin(700, (0, 0, 50, 50), viewable=False, props={"_NET_WM_PID": [CHAT]})
    stranger = _XWin(800, (300, 300, 50, 50))                             # nobody says whose
    root = _XWin(1, (0, 0, W, H), props={"_NET_ACTIVE_WINDOW": [501]}, children=[frame, popup, hidden, stranger])
    x = _x11(root, _XDisplay(res_pids={600: EDITOR}))
    windows, front = x.snapshot()
    assert [w.id for w in windows] == [501, 600, 700, 800]               # bottom to top; a frame by its client
    assert [w.pid for w in windows] == [EDITOR, EDITOR, None, None]      # the menu by X-Resource; unknown: None
    assert windows[0].app == "Gedit" and windows[0].aliases == ("gedit",) and windows[0].title == "notes.txt - gedit"
    assert windows[0].rect == (0, 0, 800, 620) and not windows[2].viewable and front == 501
    b = bnd.Binding("Gedit", bnd.ProcessId(EDITOR, "5000"), "app")
    v = bnd.view(b, windows, front, FakeProbe(), (0, 0, W, H))
    assert v.allows(60, 60) and not v.allows(310, 310)                   # its menu is shown, the stranger is not
    # no _NET_ACTIVE_WINDOW (no window manager): the input focus, walked up to its top-level window
    root.props.pop("_NET_ACTIVE_WINDOW")
    x = _x11(root, _XDisplay(res_pids=None, focus=editor_client))
    windows, front = x.snapshot()
    assert front == 501 and windows[1].pid is None                       # without X-Resource the menu is unknown


def test_the_input_source_reads_raw_events_and_a_lost_connection_is_a_stop():
    import socket
    import struct as st
    a_, b_ = socket.socketpair()
    b_.send(b"x")                                                        # the descriptor is readable

    class Ev:
        def __init__(self, evtype, detail, source, ext=131):
            self.extension, self.evtype = ext, evtype
            self.data = st.pack("=HIIH", 2, 0, detail, source) + b"\0" * 6

    queue = [Ev(lx.XI_RAW_KEY_PRESS, 9, 3), Ev(lx.XI_RAW_KEY_PRESS, 9, 5), Ev(lx.XI_RAW_MOTION, 0, 3, ext=99)]

    class D:
        def fileno(self):
            return a_.fileno()

        def pending_events(self):
            if not queue:
                raise ConnectionResetError("the X server went away")
            return len(queue)

        def next_event(self):
            return queue.pop(0)
    got, died = [], []
    src = lx.XInputSource(clock=lambda: 5.0)
    src.listen(D(), 131, frozenset({9}), frozenset({5}), got.append, died.append)
    assert [(e.kind, e.escape, e.own) for e in got] == [("key_down", True, False), ("key_down", True, True)]
    assert died and "went away" in died[0]
    src._stop.set()                                                       # stopped on purpose: not a death
    died.clear()
    src.listen(D(), 131, frozenset(), frozenset(), got.append, died.append)
    assert died == []
    a_.close()
    b_.close()


def test_an_unattended_session_never_runs_a_task_on_the_persons_own_desktop():
    # The orchestrator's decision (2026-12-23): Scout acts on a person's own desktop only while they can see it and
    # take over; a scheduled session of such a task is skipped, a VM-desktop task is not.
    from scout import campaign
    from scout.task import TaskRecord
    local = TaskRecord.create("Type a line into gedit.", tor=False)
    local.desktop, local.app = "local", "gedit"
    assert "your own desktop" in (campaign.blocked_reason(local) or "")
    vm = TaskRecord.create("Save a page from the desktop.", tor=False)
    vm.desktop = "vm"
    assert campaign.blocked_reason(vm) is None
