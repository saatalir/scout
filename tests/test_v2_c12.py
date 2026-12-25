"""V2 C12: a person's own Mac, offline. The macOS backend (scout/computer/local_mac.py) on fakes of the windows and
frames, the Accessibility API, Quartz input, the input tap, the process table and the permissions (tests/fake_mac.py);
the OS classes themselves over fake PyObjC modules; the platform table (scout/computer/local.py); the whole path
parse → driver → backend; the agent, the doctor probe and the prompt. Nothing touches the real Mac: the PyObjC
frameworks are blocked for the whole run (tests/conftest.py), no screen is captured, no event posted, no tap made,
no permission read or asked for."""

from __future__ import annotations

import json
import sys
import threading
import types
from pathlib import Path

import pytest

from fake_mac import (CHAT, CHAT_RECT, CHAT_WIN, DOCK_WIN, EDIT, EDIT_RECT, EDIT_WIN, MENU_WIN, SCALE, SECRET, W_PT,
                      H_PT, Clock, FakeGrants, FakeProbe, default_windows, mac_backend, textedit)
from scout.approvals import ApprovalPolicy
from scout.computer import binding as bnd
from scout.computer import commands as c
from scout.computer import events as ev
from scout.computer import keys as keytable
from scout.computer import local
from scout.computer import local_mac as lm
from scout.computer import person
from scout.computer import prompt as pr
from scout.computer.backend import Element
from scout.computer.capture import CaptureSettings, decode
from scout.computer.driver import Driver
from scout.computer.loop import ComputerSession

ROOT = Path(__file__).resolve().parent.parent
PW, PH = W_PT * SCALE, H_PT * SCALE


def connected(**kw):
    b, *rest = mac_backend(**kw)
    r = b.connect()
    assert r.ok, r.error
    return (b, *rest)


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
    """One turn through the driver (C3) on the Mac backend, positions in the frame's (device) pixels."""
    asked: list[str] = []
    elements = table_of(b)
    frame = b.capture(5.0).value
    t = c.parse(text, coords="pixels", size=(frame.width, frame.height), elements=elements)
    assert t.ok, t.reasons()
    d = Driver(b, ApprovalPolicy(mode), sleep=lambda s: None, ask_human=lambda s: asked.append(s) or yes)
    return d.run(t.runnable, frame.mapping), asked


def statuses(out) -> list[str]:
    return [r.status for r in out.turn.lines]


def terminal_windows() -> list[bnd.Window]:
    return [bnd.Window(EDIT_WIN, EDIT, EDIT_RECT, True, "Terminal", "zsh", ("com.apple.Terminal",)),
            *default_windows()[1:]]


# ============================================================================================ connecting
def test_connect_binds_by_pid_and_start_time_and_the_backend_is_never_disposable():
    b, *_ = mac_backend()
    r = b.connect()
    assert r.ok and r.value == {"app": "TextEdit", "pid": EDIT, "bound_by": "app", "drive": False}
    assert b.binding.process == bnd.ProcessId(EDIT, "1798000000.000100")
    assert b.disposable is False and b.platform == "macos" and b.platform in keytable.PLATFORMS
    about = b.describe()
    assert "TextEdit (pid 100)" in about and "Elements only" in about and "cmd" in about and "Apple menu" in about


@pytest.mark.parametrize("missing", [("accessibility",), ("screen_recording",), ("input_monitoring",),
                                     ("accessibility", "screen_recording", "input_monitoring")])
def test_without_all_three_permissions_scout_does_not_use_your_mac_and_names_each_one(missing):
    grants = FakeGrants(**{m: True for m in missing})
    b, screen, ax, source, *_ = mac_backend(grants=grants, environ={"TERM_PROGRAM": "iTerm.app"})
    r = b.connect()
    assert not r.ok and "without all three Scout does not use your Mac" in r.error
    for m in missing:
        p = next(x for x in lm.PERMISSIONS if x.check == m)
        assert p.pane.split(" (")[0] in r.error and p.anchor in r.error            # where, and the pane's link
    assert "turn on iTerm" in r.error and "never asks macOS" in r.error
    assert b.binding is None and source.push_fn is None and ax.log["apps"] == [] and screen.grabbed == []
    assert sorted(set(grants.calls)) == sorted(p.name for p in lm.PERMISSIONS)     # each read once, by preflight


def test_scout_never_asks_macos_for_a_permission():
    text = (ROOT / "scout" / "computer" / "local_mac.py").read_text()
    for prompt in ("CGRequestScreenCaptureAccess", "CGRequestListenEventAccess", "CGRequestPostEventAccess",
                   "AXIsProcessTrustedWithOptions", "kAXTrustedCheckOptionPrompt"):
        assert prompt not in text, prompt


def test_without_pyobjc_the_error_names_the_extra_and_off_macos_it_says_so():
    b = lm.LocalMacBackend(app="TextEdit", platform="darwin", drive=False, environ={})
    r = b.connect()                                   # tests/conftest.py blocks the frameworks: as if not installed
    assert not r.ok and "pyobjc-framework-Quartz is missing" in r.error and lm.INSTALL in r.error
    b = lm.LocalMacBackend(app="TextEdit", platform="linux", drive=False, environ={})
    r = b.connect()
    assert not r.ok and "this machine is linux" in r.error and "local_x11" in r.error


def test_the_macos_frameworks_are_blocked_for_every_test():
    for name in ("Quartz", "ApplicationServices", "AppKit", "ScreenCaptureKit"):
        with pytest.raises(ImportError):
            __import__(name)
        with pytest.raises(lm.LocalError):
            lm.imported(name)


def test_connect_refuses_without_the_input_monitor_or_an_app():
    b, *_ = mac_backend(source_fail="the tap could not be made")
    r = b.connect()
    assert not r.ok and "input monitor could not start" in r.error and "never acts on your own desktop" in r.error
    b, *_ = mac_backend(app="Mail")
    assert "no window of 'Mail'" in b.connect().error
    asked = []
    b, *_ = mac_backend(app=None, ask=lambda s: asked.append(s) or False)
    assert "did not confirm" in b.connect().error and "TextEdit (pid 100)" in asked[0]


def test_the_app_scout_runs_in_is_never_bound_even_when_it_is_not_a_parent():
    # iTerm's shells are not children of iTerm itself: the bundle macOS names for this process counts too
    windows = [bnd.Window(EDIT_WIN, EDIT, EDIT_RECT, True, "iTerm2", "zsh", ("com.googlecode.iterm2",))]
    b, *_ = mac_backend(app="iTerm2", windows=windows, own_pids=None,
                        environ={"__CFBundleIdentifier": "com.googlecode.iterm2"},
                        bundles={"com.googlecode.iterm2": [EDIT]})
    r = b.connect()
    assert not r.ok and "terminal Scout runs in" in r.error


# ============================================================================================ frames
def test_the_frame_is_grabbed_from_the_bound_apps_windows_only_and_masked_in_retina_pixels():
    b, screen, *_ = connected()
    f = b.capture(5.0).value
    assert (f.width, f.height, f.scale) == (PW, PH, SCALE) and f.mapping.region == (0.0, 0.0, W_PT, H_PT)
    assert screen.grabbed == [[EDIT_WIN, MENU_WIN]]                     # never Chat's or the Dock's window
    assert pixel(f.png, 100, 100) == (200, 180, 40)                    # TextEdit (50, 50 in points)
    assert pixel(f.png, 700, 100) == (0, 0, 0)                         # TextEdit under Chat's window: black
    assert pixel(f.png, 900, 100) == (0, 0, 0)                         # Chat itself
    assert pixel(f.png, 300, 700) == (0, 0, 0)                         # the desktop and the Dock
    assert pixel(f.png, 20, 20) == (0, 0, 0)                           # the Apple menu: never shown
    assert pixel(f.png, 250, 20) != (0, 0, 0)                          # the app's File menu title
    assert pixel(f.png, 1000, 20) == (0, 0, 0)                         # the menu bar's status items
    x, y = f.mapping.to_screen(100, 100)                               # pixels → points
    assert (x, y) == (50.25, 50.25)


def test_another_app_in_front_shows_no_menu_bar_and_gone_shows_nothing_grabbed():
    b, screen, _, _, probe, *_ = connected()
    screen.front_id = CHAT_WIN
    f = b.capture(5.0).value
    assert screen.grabbed[-1] == [EDIT_WIN] and pixel(f.png, 250, 20) == (0, 0, 0)    # Chat's menus: not grabbed
    probe.started[EDIT] = "1798000099.000000"                          # the pid reused by another process
    f = b.capture(5.0).value
    assert len(screen.grabbed) == 1 and pixel(f.png, 100, 100) == (0, 0, 0) and (f.width, f.height) == (PW, PH)


def test_the_frame_is_black_when_the_windows_move_during_the_grab():
    b, screen, *_ = connected()

    def moved():
        screen.wins = [bnd.Window(EDIT_WIN, EDIT, (0, 22, 200, 150), True, "TextEdit")] + screen.wins[1:]
    screen.on_grab = moved
    assert pixel(b.capture(5.0).value.png, 100, 100) == (0, 0, 0)


def test_pixel_layouts_and_inward_rounding():
    bgra = bytes([1, 2, 3, 255, 4, 5, 6, 255])
    assert lm.to_rgb(bgra, 2, 1, 8, "BGRA") == bytes([3, 2, 1, 6, 5, 4])
    assert lm.to_rgb(bytes([255, 1, 2, 3]), 1, 1, 4, "ARGB") == bytes([1, 2, 3])
    assert lm.to_rgb(bytes([1, 2, 3, 255]), 1, 1, 4, "RGBA") == bytes([1, 2, 3])
    padded = bytes([1, 2, 3, 255, 0, 0, 0, 0, 7, 8, 9, 255, 0, 0, 0, 0])   # rows padded to 8 bytes
    assert lm.to_rgb(padded, 1, 2, 8) == bytes([3, 2, 1, 9, 8, 7])
    with pytest.raises(lm.Refused):
        lm.to_rgb(b"\0" * 4, 2, 2, 8)
    assert lm.inward((10.3, 5, 10, 10), 2) == (21, 10, 19, 20)          # never a pixel beside the rectangle
    assert lm.inward((0, 0, 0.2, 0.2), 2) is None


def test_windows_from_the_quartz_window_list_bottom_to_top_with_the_one_in_front():
    infos = [   # front to back, as CGWindowListCopyWindowInfo gives them
        {"kCGWindowNumber": 99, "kCGWindowOwnerPID": 50, "kCGWindowOwnerName": "Window Server",
         "kCGWindowName": "Menubar", "kCGWindowLayer": 24, "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 640,
                                                                               "Height": 22}},
        {"kCGWindowNumber": 7, "kCGWindowOwnerPID": EDIT, "kCGWindowOwnerName": "TextEdit", "kCGWindowLayer": 101,
         "kCGWindowBounds": {"X": 40, "Y": 22, "Width": 100, "Height": 80}},           # its open menu
        {"kCGWindowNumber": 22, "kCGWindowOwnerPID": CHAT, "kCGWindowOwnerName": "Chat", "kCGWindowLayer": 0,
         "kCGWindowBounds": {"X": 300, "Y": 22, "Width": 340, "Height": 200}, "kCGWindowAlpha": 0},  # invisible
        {"kCGWindowNumber": 11, "kCGWindowOwnerPID": EDIT, "kCGWindowOwnerName": "TextEdit", "kCGWindowLayer": 0,
         "kCGWindowName": "Untitled", "kCGWindowBounds": {"X": 0, "Y": 22.4, "Width": 400, "Height": 300}},
        {"kCGWindowNumber": "bad"},
    ]
    windows, front, levels = lm.windows_from_info(infos, EDIT, lambda pid: ("com.apple.TextEdit",) if pid == EDIT
                                                  else ())
    assert [w.id for w in windows] == [11, 22, 7, 99] and front == 11          # the normal level, not its menu
    assert windows[0].rect == (0, 22, 400, 300) and windows[0].aliases == ("com.apple.TextEdit",)
    assert windows[1].viewable is False and levels[99] == 24
    assert lm.menu_bar_window(infos) == 99
    assert lm.windows_from_info(infos, 4242)[1] is None                        # an app with no window in front


# ============================================================================================ the element table
def test_the_element_table_walks_only_the_bound_pid_and_never_a_password_fields_value():
    b, screen, ax, *_ = connected()
    t = table_of(b)
    names = {e.name for e in t.values()}
    assert {"OK", "Odd", "Disabled", "File name", "Password", "TextEdit", "File"} <= names
    assert "Save" not in names                                         # TextEdit's, but under Chat's window
    assert "Apple" not in names and "Save…" not in names               # the Apple menu; a closed menu's items
    assert not names & {"Send to Bob", "Secret chat with Bob"} and set(ax.log["apps"]) == {EDIT}
    pw = by_name(b, "Password")
    assert pw.password and pw.value is None and pw.role == "password text"
    assert ax.values_read("pw") == [] and not [r for r in ax.log["read"] if r[0] == "under"]
    assert SECRET not in json.dumps([(e.name, e.value) for e in t.values()])
    fname = by_name(b, "File name")
    assert fname.role == "entry" and fname.rect == (220, 260, 300, 40)     # its label's name; points × 2
    assert by_name(b, "Disabled").enabled is False
    text = next(e for e in t.values() if e.role == "entry multi line")
    assert text.value == "draft text"


def test_an_open_menu_is_listed_and_a_terminal_apps_text_area_is_a_terminal():
    b, *_ = connected(apps=textedit(file_open=True))
    assert "Save…" in {e.name for e in table_of(b).values()}
    b, *_ = connected(app="Terminal", windows=terminal_windows(), apps=textedit(terminal=True))
    assert any(e.role == "terminal" and e.focused for e in table_of(b).values())


@pytest.mark.parametrize("ax_role, subrole, want", [
    ("AXButton", "", "push button"), ("AXTextField", "AXSecureTextField", "password text"),
    ("AXSecureTextField", "", "password text"), ("AXTextField", "AXSearchField", "search field"),
    ("AXRadioButton", "AXTabButton", "page tab"), ("AXCheckBox", "AXSwitch", "switch"),
    ("AXTextArea", "", "entry multi line"), ("AXMenuBarItem", "", "menu item"), ("AXWindow", "AXDialog", "dialog"),
    ("AXSplitter", "", "splitter"),
])
def test_ax_roles_are_read_as_the_gates_role_names(ax_role, subrole, want):
    from scout.computer import gate
    assert lm.scout_role(ax_role, subrole) == want
    if want != "splitter":
        assert want in gate.ROLE_KINDS                                 # the gate knows every mapped role
    assert lm.scout_role("AXTextArea", "", terminal=True) == "terminal"
    assert lm.is_secure("AXTextField", "AXSecureTextField") and not lm.is_secure("AXTextField", "")


# ============================================================================================ acting
def test_elements_only_without_scout_computer_drive():
    b, screen, ax, source, probe, clock, inp = connected(drive=False)
    out, _ = drive(b, f"press #{by_name(b, 'OK').id}")
    assert statuses(out) == ["done"] and ax.log["performed"] == [("ok", "AXPress")]
    out, _ = drive(b, f'type #{by_name(b, "File name").id} "notes"')
    assert statuses(out) == ["done"] and ("fname", "AXValue", "notes") in ax.log["set"]
    text = next(e for e in table_of(b).values() if e.role == "entry multi line")
    out, _ = drive(b, f'type #{text.id} " more"')
    assert statuses(out) == ["done"] and ("text", "AXSelectedText", 5) in ax.log["set"]
    for line in ("click 100 100", "press enter", 'type "hello"', "scroll 100 100 0 -3", "move 100 100"):
        out, _ = drive(b, line)
        assert statuses(out) == ["refused"] and "SCOUT_COMPUTER_DRIVE=yes" in out.turn.lines[0].detail, line
    out, _ = drive(b, f"press #{by_name(b, 'Odd').id}")             # no accessible press, and no pointer
    assert statuses(out) in (["failed"], ["refused"]) and "SCOUT_COMPUTER_DRIVE=yes" in out.turn.lines[0].detail
    assert b.input is None                                             # Quartz input was never even made
    out, _ = drive(b, f'type #{by_name(b, "Password").id} "x"')
    assert statuses(out) == ["refused"] and not [s for s in ax.log["set"] if s[0] == "pw"]


def test_drive_mode_posts_tagged_events_in_points_only_inside_the_bound_app():
    b, screen, ax, source, probe, clock, inp = connected(drive=True)
    out, _ = drive(b, "click 100 100")
    assert statuses(out) == ["done"]
    moves = [e for e in inp.events if e[0] == "move"]
    assert moves[-1][1:3] == (50.25, 50.25)                            # points, not pixels
    assert ("button", "left", True, 50.25, 50.25, 0) in inp.events
    assert b.monitor.own >= 3 and not b.monitor.paused                 # Scout's tagged events: never the person's
    before = len(inp.events)
    for line in ("click 700 100", "click 900 100", "click 300 700", "click 20 20"):   # under Chat, Chat, Dock, Apple
        out, _ = drive(b, line)
        assert statuses(out) == ["refused"] and "outside TextEdit's windows" in out.turn.lines[0].detail, line
    assert not [e for e in inp.events[before:] if e[0] == "button"]
    out, _ = drive(b, f"press #{by_name(b, 'Odd').id}")               # no accessible press: a click at its centre
    assert statuses(out) == ["done"] and inp.events[-1][:3] == ("button", "left", False)
    assert inp.events[-1][3:5] == (130.0, 270.0)            # its centre, in points


def test_shortcuts_carry_their_modifier_flags_and_keys_have_mac_key_codes():
    b, screen, ax, source, probe, clock, inp = connected(drive=True)
    out, _ = drive(b, "press cmd+s")
    assert statuses(out) == ["done"]
    keys = [e for e in inp.events if e[0] == "key"]
    cmd = lm.MODIFIER_FLAGS["cmd"]
    assert keys == [("key", 55, True, cmd), ("key", 1, True, cmd), ("key", 1, False, cmd), ("key", 55, False, 0)]
    assert b.held().value == []
    for k in keytable.KEYS:                                            # every key a Mac has, a key code
        name = k.on.get("macos")
        if name is not None:
            assert name in lm.KEY_CODES, k.name
    with pytest.raises(local.Cut, match="no insert key on a Mac"):
        lm.key_code("insert")


@pytest.mark.parametrize("chord", ["cmd+space", "cmd+tab", "cmd+alt+escape", "ctrl+cmd+q", "cmd+shift+q",
                                   "ctrl+up", "cmd+shift+4"])
def test_macos_own_shortcuts_are_refused_before_anything_is_sent(chord):
    b, screen, ax, source, probe, clock, inp = connected(drive=True)
    out, asked = drive(b, f"press {chord}")
    assert statuses(out) == ["refused"] and "macOS's own shortcut" in out.turn.lines[0].detail
    assert not [e for e in inp.events if e[0] == "key" and e[2]] or all(
        e[1] in (55, 59, 58, 56) for e in inp.events if e[0] == "key" and e[2])     # at most a modifier went down
    assert b.held().value == []                                        # and it was let go
    out, _ = drive(b, "press cmd+z")                                   # the app's own shortcuts are fine
    assert statuses(out) == ["done"]
    assert b.post([ev.MouseMove(50, 50), ev.KeyDown("cmd"), ev.Text(" ")]).ok is False      # typing under cmd
    assert b.held().value == []
    assert lm.system_shortcut({"cmd", "space"}).what.startswith("opens Spotlight")
    assert lm.system_shortcut({"cmd", "s"}) is None


def test_typing_goes_one_character_at_a_time_and_the_person_cuts_it_short():
    b, screen, ax, source, probe, clock, inp = connected(drive=True)
    count = []

    def on_key(code):
        count.append(code)
        if len(count) == 3:
            source.person("key_down")
    inp.on_key = on_key
    r = b.post([ev.MouseMove(50, 50), ev.Text("abcdefgh")])
    assert not r.ok and "using the computer" in r.error and inp.typed() == 3 and b.held().value == []


@pytest.mark.parametrize("change", ["gone", "reused-pid", "other-front", "closed"])
def test_every_acting_line_is_refused_while_the_app_is_gone_or_not_in_front(change):
    b, screen, ax, source, probe, clock, inp = connected(drive=True)
    ok = by_name(b, "OK")
    elements = table_of(b)
    frame = b.capture(5.0).value
    if change == "gone":
        del probe.started[EDIT]
    elif change == "reused-pid":
        probe.started[EDIT] = "1798000555.000001"
    elif change == "other-front":
        screen.front_id = CHAT_WIN
    elif change == "closed":
        screen.wins = screen.wins[1:]
    before = len(inp.events)
    for line in (f"press #{ok.id}", "click 100 100", "press enter", f'type #{ok.id} "x"'):
        t = c.parse(line, coords="pixels", size=(PW, PH), elements=elements)
        out = Driver(b, ApprovalPolicy("auto"), sleep=lambda s: None).run(t.runnable, frame.mapping)
        assert statuses(out) in (["refused"], ["failed"]), (change, line)
    assert ax.log["performed"] == [] and len(inp.events) == before
    assert not b.open("TextEdit", "app").ok and "open is refused" in b.open("https://example.org/", "url").error
    if change == "other-front":
        screen.front_id = EDIT_WIN
        out, _ = drive(b, f"press #{ok.id}")
        assert statuses(out) == ["done"] and ax.log["performed"] == [("ok", "AXPress")]


def test_an_element_that_changed_since_the_table_is_refused():
    b, screen, ax, *_ = connected()
    ok = by_name(b, "OK")
    ax.apps[EDIT].kids[0].kids[2].attrs["AXTitle"] = "Delete everything"
    r = b.act(ok, "press")
    assert not r.ok and r.code == "changed" and ax.log["performed"] == []


def test_scout_lets_go_only_of_what_it_pressed_itself():
    b, screen, ax, source, probe, clock, inp = connected(drive=True)
    assert b.post([ev.MouseMove(50, 50), ev.KeyDown("ctrl"), ev.MouseDown("left")]).value is None
    assert sorted(b.held().value) == ["ctrl", "mouse_left"]
    assert sorted(b.release_all().value) == ["ctrl", "mouse_left"]
    assert inp.events[-2][:3] == ("button", "left", False) and inp.events[-1][:3] == ("key", 59, False)
    assert b.held().value == []


# ============================================================================================ the person
def test_the_tap_maps_quartz_events_and_scouts_tag_makes_them_its_own():
    esc = lm.from_quartz(lm.EV_KEY_DOWN, lm.ESCAPE_KEYCODE, 0, 1.0)
    assert (esc.kind, esc.escape, esc.own) == ("key_down", True, False)
    assert lm.from_quartz(lm.EV_KEY_DOWN, lm.ESCAPE_KEYCODE, lm.SCOUT_TAG, 1.0).own
    assert lm.from_quartz(lm.EV_KEY_DOWN, 1, 0, 1.0).escape is False
    assert lm.from_quartz(lm.EV_KEY_UP, lm.ESCAPE_KEYCODE, 0, 1.0).escape is False
    assert lm.from_quartz(lm.EV_FLAGS, 55, 0, 1.0).kind == "key_down"            # cmd pressed alone: the person
    assert lm.from_quartz(lm.EV_SCROLL, None, 0, 1.0).kind == "scroll"
    assert lm.from_quartz(lm.EV_RIGHT_DOWN, None, 0, 1.0).kind == "button_down"
    assert lm.from_quartz(lm.EV_LEFT_DRAG, None, lm.SCOUT_TAG, 1.0).own
    assert lm.from_quartz(99, None, 0, 1.0) is None
    assert [s.name for s in person.SOURCES if s.platform == "macos"] == ["quartz-tap"]
    assert person.source_for("macos").load() is lm.TapSource


def test_the_persons_input_pauses_lets_go_and_idle_resumes():
    b, screen, ax, source, probe, clock, inp = connected(drive=True)
    assert b.post([ev.MouseMove(50, 50), ev.KeyDown("cmd")]).value is None
    assert source.person("button_down") == person.PAUSE
    assert b.held().value == [] and inp.events[-1] == ("key", 55, False, 0)      # let go at once
    out, _ = drive(b, f"press #{by_name(b, 'OK').id}")
    assert statuses(out) == ["refused"] and "using the computer" in out.turn.lines[0].detail
    clock.advance(person.IDLE_SECONDS + 0.1)
    out, _ = drive(b, f"press #{by_name(b, 'OK').id}")
    assert statuses(out) == ["done"] and ax.log["performed"] == [("ok", "AXPress")]


def test_escape_twice_stops_the_run_through_c10(tmp_path):
    from scout import stop as stopping
    watch = stopping.Watcher(tmp_path)

    def on_stop(reason):
        watch.trigger(stopping.Request(who=person.WHO, at=1.0, reason=reason), "person-keys")
    b, screen, ax, source, probe, clock, inp = connected(drive=True, on_stop=on_stop)
    assert b.post([ev.MouseMove(50, 50), ev.KeyDown("shift")]).value is None
    source.person("key_down", escape=True)
    clock.advance(0.2)
    source.person("key_down", escape=True)
    assert watch.request is not None and watch.request.who == person.WHO and watch.where == "person-keys"
    assert b.held().value == []
    out, _ = drive(b, f"press #{by_name(b, 'OK').id}")
    assert statuses(out) == ["refused"] and "stopped from the keyboard" in out.turn.lines[0].detail


# ============================================================================================ the whole path and gates
def test_the_whole_path_parse_driver_backend_on_the_bound_app():
    b, screen, ax, *_ = connected()
    s = ComputerSession(b, llm=Model([]), policy=ApprovalPolicy("auto"), coords="pixels",
                        settings=CaptureSettings(quiet_ms=0, settle_ms=0), clock=lambda: 0.0, sleep=lambda x: None)
    first = s.open()
    assert '"OK"' in first.result["elements"] and "Send to Bob" not in first.result["elements"]
    assert "Secret chat" not in json.dumps(first.result) and SECRET not in json.dumps(first.result)
    ok = next(e for e in s.last.listed.values() if e.name == "OK")
    t = s.act(f"press #{ok.id}")
    assert t.ok and ax.log["performed"] == [("ok", "AXPress")] and t.record["app"] == "TextEdit"


@pytest.mark.parametrize("unknown", ["press up", "press ctrl+r"])
def test_an_unchecked_command_asks_the_person_on_this_backend(unknown):
    b, *_ = connected(drive=True, app="Terminal", windows=terminal_windows(), apps=textedit(terminal=True))
    for mode, yes, want in (("auto", True, "done"), ("auto", False, "refused"), ("deny", True, "refused")):
        out, asked = drive(b, f'type "git"\n{unknown}\npress enter', mode=mode, yes=yes)
        assert statuses(out) == ["done", "done", want], (mode, statuses(out))
        assert out.rulings[-1].verdict.rule == "unchecked-command"
        assert bool(asked) is (mode != "deny")


@pytest.mark.parametrize("line", ["rm -rf src", "git reset --hard HEAD~3", "shutdown -h now"])
def test_a_destructive_command_asks_the_person_on_this_backend(line):
    b, screen, ax, source, probe, clock, inp = connected(drive=True, app="Terminal", windows=terminal_windows(),
                                                         apps=textedit(terminal=True))
    out, asked = drive(b, f'type "{line}"\npress enter', mode="auto", yes=False)
    assert statuses(out) == ["done", "refused"] and out.rulings[-1].verdict.rule == "destructive-command"
    assert asked and not [e for e in inp.events if e[0] == "key" and e[1] == 36]     # Return never posted


def test_an_unattended_session_skips_a_task_on_your_own_mac():
    from scout import campaign
    from scout.task import TaskRecord
    rec = TaskRecord.create("Write a line in TextEdit.", tor=False)
    rec.desktop, rec.app = "local", "TextEdit"
    assert "your own desktop" in (campaign.blocked_reason(rec) or "")


# ============================================================================================ the platform table
def test_the_backend_and_the_checks_are_picked_by_platform(monkeypatch):
    from scout.computer import local_x11 as lx
    assert local.backend_class("darwin") is lm.LocalMacBackend
    assert local.backend_class("linux") is lx.LocalX11Backend
    with pytest.raises(local.LocalError, match="not supported on win32"):
        local.backend_class("win32")
    assert [p.name for p in local.LOCAL_PLATFORMS] == ["linux", "macos"]
    assert all(p.name in keytable.PLATFORMS and p.meaning for p in local.LOCAL_PLATFORMS)
    assert local.preflight("win32")[0].name == "platform" and not local.preflight("win32")[0].ok
    monkeypatch.setattr(local, "current_platform", lambda: "darwin")
    made = {}

    def factory(**kw):
        made.update(kw)
        return "backend"
    monkeypatch.setattr(lm, "LocalMacBackend", factory)
    d = local.LocalDesktop("t1", app="TextEdit")
    assert d.backend() == "backend" and made["app"] == "TextEdit" and "your Mac" in d.start()["desktop"]


# ============================================================================================ preflight and the doctor
def test_preflight_names_each_missing_permission_with_where_to_grant_it():
    env = {"TERM_PROGRAM": "Apple_Terminal"}
    ok = lm.preflight(env, "darwin", grants=FakeGrants(), modules=lambda m: object(),
                      open_source=lambda: types.SimpleNamespace(start=lambda push, died: None, stop=lambda: None))
    assert [k.name for k in ok] == ["macos", "pyobjc", "accessibility", "screen-recording", "input-monitoring",
                                    "input-monitor", "drive"] and all(k.ok for k in ok)
    bad = lm.preflight(env, "darwin", grants=FakeGrants(accessibility=True, input_monitoring=True),
                       modules=lambda m: object())
    by = {k.name: k for k in bad}
    assert not by["accessibility"].ok and "Privacy_Accessibility" in by["accessibility"].fix
    assert "Terminal" in by["accessibility"].detail and by["screen-recording"].ok
    assert not by["input-monitoring"].ok and "Input Monitoring" in by["input-monitoring"].fix
    assert "input-monitor" not in by                                   # no tap is even tried without the permission

    def no_quartz(m):
        raise lm.LocalError(f"{m} is missing", lm.INSTALL)
    assert lm.preflight(env, "darwin", modules=no_quartz)[-1].name == "pyobjc"
    assert lm.preflight(env, "linux")[0].ok is False


def test_the_doctor_probe_reports_every_missing_permission(monkeypatch):
    from scout import doctor
    monkeypatch.setattr(local, "current_platform", lambda: "darwin")
    monkeypatch.setattr(lm, "preflight", lambda: [
        local.Check("macos", True, "macOS"),
        local.Check("accessibility", False, "Accessibility is missing", "open … Privacy_Accessibility"),
        local.Check("screen-recording", False, "Screen Recording is missing", "open … Privacy_ScreenCapture"),
        local.Check("input-monitoring", True, "granted")])
    r = doctor._p_local_desktop(doctor.Context(desktop="local"))
    assert r.status == doctor.FAIL and "accessibility" in r.detail and "screen-recording" in r.detail
    assert "Privacy_Accessibility" in r.fix and "Privacy_ScreenCapture" in r.fix


# ============================================================================================ the OS classes (fake PyObjC)
class _Struct(types.SimpleNamespace):
    pass


def fake_quartz(log: list) -> types.ModuleType:
    q = types.ModuleType("Quartz")
    for i, name in enumerate(("kCGSessionEventTap", "kCGHeadInsertEventTap", "kCGEventTapOptionListenOnly",
                              "kCGEventTapOptionDefault", "kCFRunLoopCommonModes", "kCGHIDEventTap",
                              "kCGEventSourceStateHIDSystemState", "kCGMouseButtonLeft", "kCGMouseButtonRight",
                              "kCGMouseButtonCenter", "kCGMouseEventClickState", "kCGScrollEventUnitLine",
                              "kCGWindowListOptionOnScreenOnly", "kCGWindowListExcludeDesktopElements",
                              "kCGNullWindowID", "kCGWindowImageBoundsIgnoreFraming")):
        setattr(q, name, 1000 + i)
    run = threading.Event()
    q.taps = []

    def tap_create(where, place, option, mask, callback, refcon):
        q.taps.append({"option": option, "mask": mask, "callback": callback})
        log.append(("tap", option))
        return "tap"
    q.CGEventTapCreate = tap_create
    q.CGEventTapEnable = lambda tap, on: log.append(("enable", on))
    q.tap_enabled = True
    q.CGEventTapIsEnabled = lambda tap: q.tap_enabled
    import os as _os
    q.CGGetEventTapList = lambda n, a, b: (0, [_Struct(tappingProcess=_os.getpid(), options=q.kCGEventTapOptionListenOnly,
                                                     eventsOfInterest=t["mask"], enabled=True) for t in q.taps],
                                           len(q.taps))
    q.CFMachPortCreateRunLoopSource = lambda a, tap, b: "source"
    q.CFRunLoopGetCurrent = lambda: "loop"
    q.CFRunLoopAddSource = lambda loop, src, mode: None
    q.CFRunLoopRun = lambda: run.wait(5)
    q.CFRunLoopStop = lambda loop: run.set()
    q.run = run
    q.CGEventGetIntegerValueField = lambda e, field: e.get(field, 0)
    q.CGEventSourceCreate = lambda state: "src"
    q.CGEventSourceSetLocalEventsSuppressionInterval = lambda s, v: None

    def make(kind):
        def fn(*a):
            e = {"kind": kind, "args": a}
            log.append(("made", e))
            return e
        return fn
    q.CGEventCreateMouseEvent = make("mouse")
    q.CGEventCreateKeyboardEvent = make("key")
    q.CGEventCreateScrollWheelEvent = make("scroll")
    q.CGEventKeyboardSetUnicodeString = lambda e, n, s: e.update(text_len=n)
    q.CGEventSetFlags = lambda e, f: e.update(flags=f)

    def set_field(e, field, value):
        e[field] = value
    q.CGEventSetIntegerValueField = set_field
    q.CGEventPost = lambda where, e: log.append(("post", where, e))
    return q


def test_the_tap_is_listen_only_is_never_made_without_input_monitoring_and_maps_its_events(monkeypatch):
    log: list = []
    q = fake_quartz(log)
    monkeypatch.setitem(sys.modules, "Quartz", q)
    src = lm.TapSource(grants=FakeGrants(input_monitoring=True))
    with pytest.raises(lm.LocalError, match="Input Monitoring is not granted"):
        src.start(lambda e: None, lambda why: None)
    assert q.taps == []                                                # never even tried: no prompt
    got, died = [], []
    src = lm.TapSource(clock=lambda: 7.0, grants=FakeGrants())
    src.start(got.append, died.append)
    tap = q.taps[0]
    assert tap["option"] == q.kCGEventTapOptionListenOnly and tap["option"] != q.kCGEventTapOptionDefault
    assert tap["mask"] & (1 << lm.EV_KEY_DOWN) and tap["mask"] & (1 << lm.EV_MOVED)
    cb = tap["callback"]
    event = {lm.FIELD_KEYCODE: lm.ESCAPE_KEYCODE}
    assert cb(None, lm.EV_KEY_DOWN, event, None) is event                # passed through untouched
    cb(None, lm.EV_KEY_DOWN, {lm.FIELD_KEYCODE: 1, lm.FIELD_USER_DATA: lm.SCOUT_TAG}, None)
    cb(None, lm.EV_TAP_DISABLED_TIMEOUT, {}, None)                       # the system disabled it: on again
    assert [(e.kind, e.escape, e.own, e.at) for e in got] == [("key_down", True, False, 7.0),
                                                             ("key_down", False, True, 7.0)]
    assert log.count(("enable", True)) == 2
    src.stop()
    assert died == []                                                  # stopped on purpose: not a death
    # the run loop ending by itself is a death (the person could not stop Scout any more)
    q.run.clear()
    src = lm.TapSource(grants=FakeGrants())
    src.start(got.append, died.append)
    src._loop = None
    q.run.set()
    src._thread.join(2)
    assert died and "run loop ended" in died[0]


def test_quartz_input_tags_every_event_and_sets_flags_and_click_counts(monkeypatch):
    log: list = []
    q = fake_quartz(log)
    monkeypatch.setitem(sys.modules, "Quartz", q)
    inp = lm.QuartzInput.open()
    inp.move(10, 20, (), 0)
    inp.button("left", True, 10, 20, 0)
    inp.button("left", False, 10, 20, 0)
    inp.button("left", True, 10, 20, 0)
    inp.button("left", False, 10, 20, 0)
    inp.key(1, True, lm.MODIFIER_FLAGS["cmd"])
    inp.text("é", 0)
    inp.scroll(0, -3, 0)
    posted = [e for kind, *rest in log if kind == "post" for e in [rest[1]]]
    assert all(e[lm.FIELD_USER_DATA] == lm.SCOUT_TAG for e in posted) and len(posted) == 9
    assert all(rest[0] == q.kCGHIDEventTap for kind, *rest in log if kind == "post")
    clicks = [e[q.kCGMouseEventClickState] for e in posted if e["kind"] == "mouse" and q.kCGMouseEventClickState in e]
    assert clicks == [1, 1, 2, 2]                                       # the second click is a double click
    key = next(e for e in posted if e["kind"] == "key")
    assert key["flags"] == lm.MODIFIER_FLAGS["cmd"] and key["args"][1:] == (1, True)
    assert [e.get("text_len") for e in posted if e["kind"] == "key"][1:] == [1, 1]
    assert next(e for e in posted if e["kind"] == "scroll")["args"][3:] == (-3, 0)


def test_quartz_windows_and_capture_through_fake_pyobjc(monkeypatch):
    log: list = []
    q = fake_quartz(log)
    q.CGMainDisplayID = lambda: 1
    q.CGDisplayBounds = lambda d: _Struct(size=_Struct(width=4.0, height=2.0))
    q.CGDisplayCopyDisplayMode = lambda d: "mode"
    q.CGDisplayModeGetPixelWidth = lambda m: 8
    q.CGDisplayModeGetPixelHeight = lambda m: 4
    q.CGWindowListCopyWindowInfo = lambda opts, wid: [
        {"kCGWindowNumber": 11, "kCGWindowOwnerPID": EDIT, "kCGWindowOwnerName": "TextEdit", "kCGWindowLayer": 0,
         "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 4, "Height": 2}}]
    q.CGWindowListCreateImageFromArray = lambda bounds, ids, opt: log.append(("grab", list(ids))) or "image"
    q.CGImageGetWidth, q.CGImageGetHeight = (lambda i: 8), (lambda i: 4)
    q.CGImageGetBitsPerPixel, q.CGImageGetBytesPerRow = (lambda i: 32), (lambda i: 32)
    q.kCGBitmapByteOrderMask, q.kCGBitmapByteOrder32Little, q.kCGBitmapAlphaInfoMask = 0x7000, 0x2000, 0x1F
    q.kCGImageAlphaPremultipliedFirst, q.kCGImageAlphaFirst, q.kCGImageAlphaNoneSkipFirst = 2, 4, 6
    q.CGImageGetBitmapInfo = lambda i: 0x2000 | 2
    q.CGImageGetDataProvider = lambda i: "provider"
    q.CGDataProviderCopyData = lambda p: bytes([1, 2, 3, 255]) * 32
    appkit = types.ModuleType("AppKit")
    running = _Struct(processIdentifier=lambda: EDIT, bundleIdentifier=lambda: "com.apple.TextEdit",
                      localizedName=lambda: "TextEdit")
    appkit.NSWorkspace = _Struct(sharedWorkspace=lambda: _Struct(frontmostApplication=lambda: running))
    appkit.NSRunningApplication = _Struct(runningApplicationWithProcessIdentifier_=lambda pid: running,
                                          runningApplicationsWithBundleIdentifier_=lambda b: [running])
    monkeypatch.setitem(sys.modules, "Quartz", q)
    monkeypatch.setitem(sys.modules, "AppKit", appkit)
    s = lm.QuartzWindows.open()
    windows, front = s.snapshot()
    assert front == 11 and windows[0].aliases == ("com.apple.TextEdit",) and s.pids_of_bundle("x") == [EDIT]
    assert s.size() == (4.0, 2.0) and s.pixel_size() == (8, 4)
    data, w, h, row, layout = s.grab([11], EDIT)                       # ScreenCaptureKit is blocked here: Quartz
    assert ("grab", [11]) in log and s.capture_used == "quartz-windows" and (w, h, layout) == (8, 4, "BGRA")
    assert [c_.name for c_ in lm.CAPTURES] == ["screencapturekit", "quartz-windows"]


def test_the_accessibility_layer_reads_attributes_points_and_sizes_through_fake_pyobjc(monkeypatch):
    a = types.ModuleType("ApplicationServices")
    a.kAXValueCGPointType, a.kAXValueCGSizeType = 1, 2
    attrs = {"AXRole": "AXButton", "AXPosition": ("p", 3.0, 4.0), "AXSize": ("s", 5.0, 6.0), "AXChildren": ["c"]}
    a.AXUIElementCreateApplication = lambda pid: f"app-{pid}"
    a.AXUIElementSetMessagingTimeout = lambda el, s: None
    a.AXUIElementCopyAttributeValue = lambda el, name, x: (0, attrs[name]) if name in attrs else (-25205, None)
    a.AXValueGetValue = lambda v, kind, x: (True, _Struct(x=v[1], y=v[2]) if kind == 1 else
                                            _Struct(width=v[1], height=v[2]))
    a.AXUIElementCopyActionNames = lambda el, x: (0, ["AXPress", "AXShowMenu"])
    a.AXUIElementPerformAction = lambda el, action: 0
    a.AXUIElementIsAttributeSettable = lambda el, name, x: (0, name == "AXFocused")
    a.AXUIElementSetAttributeValue = lambda el, name, v: 0
    monkeypatch.setitem(sys.modules, "ApplicationServices", a)
    ax = lm.MacAX.open()
    el = ax.app(EDIT)
    assert el == "app-100" and ax.attr(el, "AXRole") == "AXButton" and ax.attr(el, "AXTitle") is None
    assert ax.rect(el) == (3.0, 4.0, 5.0, 6.0) and ax.children(el) == ["c"]
    assert ax.actions(el) == ["AXPress", "AXShowMenu"] and ax.perform(el, "AXPress")
    assert ax.settable(el, "AXFocused") and not ax.settable(el, "AXValue") and ax.set(el, "AXFocused", True)


def test_process_start_times_come_from_libproc():
    import struct as st
    info = bytearray(lm.BSDINFO_SIZE)
    st.pack_into("=I", info, lm.BSDINFO_PPID, 42)
    st.pack_into("=QQ", info, lm.BSDINFO_START, 1798000000, 123)
    p = lm.LibprocProbe(lambda pid: bytes(info) if pid == 7 else None)
    assert p.start_time(7) == "1798000000.000123" and p.parent(7) == 42
    assert p.start_time(8) is None and p.parent(8) is None
    assert lm.LibprocProbe(lambda pid: b"short").start_time(7) is None


@pytest.mark.skipif(sys.platform != "darwin", reason="libproc is macOS's")
def test_libproc_reads_this_process_on_a_mac():
    import os
    p = lm.LibprocProbe()                    # reads the process table only: nothing on the screen or the input
    assert p.parent(os.getpid()) == os.getppid() and p.start_time(os.getpid())
    assert local.ancestors(p) >= {os.getpid(), os.getppid()}


# ============================================================================================ the prompt and the agent
def test_the_macos_prompt_section():
    text = pr.section("macos", "grid", disposable=False)
    assert "the person's own macOS desktop" in text and "cmd (⌘) is the shortcut key" in text
    assert "menu bar" in text and "Never use Spotlight" in text and "Apple menu" in text
    assert "refuses those shortcuts" in text
    assert "a disposable Linux desktop" in pr.section("linux", "grid")


from test_v2_c6_c8 import FAST, Model, _client, act, call, tool_results  # noqa: E402


def test_the_agent_opens_your_own_mac_bound_to_the_app_and_acts_there(monkeypatch):
    from scout.agent import Scout
    from scout.resilience import RetryPolicy
    from scout.task import TaskRecord
    made = {}
    real = lm.LocalMacBackend

    def factory(**given):
        b, screen, ax, source, probe, clock, inp = mac_backend(app=given["app"], ask=given["ask"],
                                                               on_stop=given["on_stop"], cls=real)
        made.update(backend=b, ax=ax, source=source)
        return b
    monkeypatch.setattr(local, "current_platform", lambda: "darwin")
    monkeypatch.setattr(lm, "LocalMacBackend", factory)
    rec = TaskRecord.create("Press OK in TextEdit", tor=False)
    rec.desktop, rec.app = "local", "TextEdit"
    script = [[call("desktop_open")], act("press #1"), [call("desktop_close")]]
    s = Scout(rec, llm=Model(script), client_factory=_client, ask_approval=lambda q: True,
              approvals=ApprovalPolicy("auto"), verify=False,
              model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None), computer_options=FAST)
    out = s.run()
    results = tool_results(out)
    assert "error" not in results[0], results[0]
    assert "bound to TextEdit (pid 100)" in results[0]["note"] and results[0]["desktop"] == "your own (your Mac)"
    assert "Send to Bob" not in json.dumps(results) and SECRET not in json.dumps(results)
    assert made["ax"].log["performed"] and made["source"].stopped and results[2].get("closed") is True


def test_the_docs_name_the_mac_backend():
    agents = (ROOT / "AGENTS.md").read_text()
    assert "scout/computer/local_mac.py" in agents and "Add a desktop platform" in agents
    setup = (ROOT / "docs" / "SETUP.md").read_text()
    assert "scripts/mac_desktop_check.py" in setup and "Input Monitoring" in setup and lm.INSTALL in setup
    row = next(line for line in (ROOT / "docs" / "V2.md").read_text().splitlines() if line.startswith("| C12 |"))
    assert "**Built**" in row or "**Merged**" in row          # built on its branch, then merged into v2


def test_the_live_check_says_what_it_will_do_and_does_nothing_without_a_yes(monkeypatch, capsys):
    import importlib.util
    import subprocess
    spec = importlib.util.spec_from_file_location("mac_desktop_check", ROOT / "scripts" / "mac_desktop_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def never(*a, **kw):
        raise AssertionError("the check acted before the person said yes")
    monkeypatch.setattr(subprocess, "run", never)
    monkeypatch.setattr(subprocess, "Popen", never)
    monkeypatch.setattr(mod.lm, "preflight", never)
    monkeypatch.setattr("builtins.input", lambda q="": "n")
    monkeypatch.setattr(sys, "argv", ["mac_desktop_check.py"])
    monkeypatch.setattr(sys, "platform", "darwin")
    assert mod.main() == 1
    out = capsys.readouterr().out
    assert "This check will:" in out and "TextEdit" in out and "Nothing was done." in out
