"""V2 C4: the desktop helper (deploy/desktop/desk-helper) and its backend (scout/computer/desktop_backend.py), offline.

- The helper's operations, in this process, on tests/fake_desk.py's fake X11 screen and scripted accessibility bus.
- The backend against the helper run as a subprocess through tests/fake_ssh.py and tests/fake_podman.py (`podman
  exec -i <container> desk-helper` runs tests/fake_desk_helper.py): every method, timeouts, a lost connection with
  a key held, a helper of another version, a password field's text never on the wire.
- The whole path: parse → Driver → VMDesktopBackend → helper.
- The image: what the label's hash covers, a missing or old image built once, a failed build reported.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fake_desk  # noqa: E402
from scout import desktop  # noqa: E402
from scout.approvals import ApprovalPolicy  # noqa: E402
from scout.browser.config import Host  # noqa: E402
from scout.computer import backend as b  # noqa: E402
from scout.computer import commands as c  # noqa: E402
from scout.computer import desktop_backend as db  # noqa: E402
from scout.computer import events as ev  # noqa: E402
from scout.computer import capture as cap  # noqa: E402
from scout.computer.driver import Driver  # noqa: E402
from timing import wait_for  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
dh = fake_desk.dh
SECRET = fake_desk.SECRET


def helper(tree: dict | None = None, **kw) -> "dh.Helper":
    spawned: list = []
    h = dh.Helper(fake_desk.FakeScreen(), fake_desk.FakeBus(tree), spawn=spawned.append, **kw)
    h.spawned = spawned
    return h


def ask(h, op: str, **args) -> dict:
    out = h.handle(json.dumps({"id": 1, "op": op, "args": args}))
    return out


def ok(h, op: str, **args):
    out = ask(h, op, **args)
    assert out["ok"], out
    return out["value"]


def by_name(table: list[dict], name: str) -> dict:
    return next(e for e in table if e["name"] == name)


# =============================================================================================== the helper itself

def test_the_element_table_lists_what_is_on_the_screen_and_never_reads_a_password():
    h = helper()
    table = ok(h, "elements")["elements"]
    names = [e["name"] for e in table]
    assert "Off screen" not in names and "Hidden" not in names            # off the screen; not SHOWING
    assert "inside the password field" not in names                      # nothing under a password field is walked
    pw = by_name(table, dh.PASSWORD_LABEL)
    assert pw["password"] is True and pw["role"] == "password text" and pw["value"] is None
    assert "pw" not in h.bus.log["text"] and "pwinner" not in h.bus.log["text"]   # no Text call on it
    assert SECRET not in json.dumps(table)
    assert by_name(table, "User name")["value"] == "alice" and by_name(table, "User name")["role"] == "entry"
    assert by_name(table, "Notes")["role"] == "entry multi line"           # a text area is not a one-line entry
    assert by_name(table, "Later")["enabled"] is False
    # Controls first, then disabled ones, then text, then named containers; ids follow that order.
    assert [e["id"] for e in table] == list(range(1, len(table) + 1))
    assert names.index("Log in") < names.index("Later") < names.index("Sign in") < names.index("Fixture")
    again = ok(h, "elements")["elements"]
    assert again == table                                                  # an unchanged screen: the same ids


def test_the_roles_the_gate_reads():
    from scout.computer.gate import role_kind, LINE, MESSAGE, PASSWORD, CONTROL
    from scout.computer.backend import Element
    table = ok(helper(), "elements")["elements"]
    kind = {e["name"]: role_kind(Element(e["id"], e["role"], e["name"], password=e["password"])) for e in table}
    assert (kind["User name"], kind["Notes"], kind[dh.PASSWORD_LABEL], kind["Log in"]) == (LINE, MESSAGE, PASSWORD, CONTROL)
    n = dh.Node(61, "text", "Body", "", frozenset({"single_line", "editable"}), frozenset(), (0, 0, 1, 1))
    assert dh.role_of(n) == "entry"
    assert dh.role_of(dh.Node(40, "Passworttext", "", "", frozenset(), frozenset(), None)) == "password text"


def test_an_empty_desktop_is_an_empty_table_and_a_missing_bus_is_an_error_with_its_fix(monkeypatch):
    assert ok(helper({"apps": [], "nodes": {}}), "elements") == {"elements": [], "partial": None}
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    h = dh.Helper(fake_desk.FakeScreen(), None)
    out = ask(h, "elements")
    assert not out["ok"] and out["code"] == "unsupported" and "accessibility bus is missing" in out["error"]
    assert "open it again" in out["fix"]
    hello = ok(h, "hello")
    assert hello["accessibility"] is False and "accessibility bus" in hello["accessibility_error"]
    assert ok(h, "capture")["width"] == 1280                               # screenshots still work
    assert ok(h, "post", events=[{"t": "move", "x": 5, "y": 6}]) is None   # and raw input


def test_a_huge_or_stuck_tree_gives_a_partial_table_never_a_hang(monkeypatch):
    many = {f"b{i}": fake_desk.node("push button", f"B{i}", (i % 1000, i // 1000 * 30, 10, 10),
                                    interfaces=("Component", "Action"), actions=["click"]) for i in range(400)}
    many["app"] = fake_desk.node("application", "big", children=list(many), interfaces=())
    out = ok(helper({"apps": ["app"], "nodes": many}), "elements")
    assert len(out["elements"]) == dh.MAX_ELEMENTS and "more than" in out["partial"]
    monkeypatch.setattr(dh, "MAX_NODES", 50)
    out = ok(helper({"apps": ["app"], "nodes": many}), "elements")
    assert "nodes" in out["partial"] and len(out["elements"]) < 50
    monkeypatch.setattr(dh, "MAX_NODES", 3000)
    stuck = fake_desk.login_tree()
    stuck["nodes"]["notes"]["hang"] = 0.3
    stuck["nodes"]["remember"]["hang"] = 0.3
    monkeypatch.setattr(dh, "WALK_SECONDS", 0.2)
    began = time.monotonic()
    out = ok(helper(stuck), "elements")
    assert time.monotonic() - began < 2 and "longer than" in out["partial"]
    assert any(e["name"] == "User name" for e in out["elements"])           # what was read before is kept


def test_capture_is_a_png_and_an_unchanged_screen_costs_no_pixels():
    from scout import vision
    h = helper()
    first = ok(h, "capture")
    data = base64.b64decode(first["png_b64"])
    assert vision.png_size(data) == (1280, 800)
    assert (cap.decode(data).image.width, cap.decode(data).image.height) == (1280, 800)   # C5 reads it
    same = ok(h, "capture", since=first["hash"])
    assert same["unchanged"] is True and "png_b64" not in same
    h.screen.s["look"] = 1
    changed = ok(h, "capture", since=first["hash"])
    assert changed["unchanged"] is False and changed["hash"] != first["hash"] and changed["png_b64"]


def test_pixels_are_read_whatever_the_layout():
    bgrx = bytes([1, 2, 3, 0, 4, 5, 6, 0])
    assert dh.to_rgb(bgrx, 2, 1, dh.PixelFormat(32, 8, 0xFF0000, 0xFF00, 0xFF, True)) == bytes([3, 2, 1, 6, 5, 4])
    xrgb_msb = bytes([0, 3, 2, 1, 0, 6, 5, 4])
    assert dh.to_rgb(xrgb_msb, 2, 1, dh.PixelFormat(32, 8, 0xFF0000, 0xFF00, 0xFF, False)) == bytes([3, 2, 1, 6, 5,
                                                                                                    4])
    padded = bytes([1, 2, 3, 9, 9, 9]) + bytes([4, 5, 6, 9, 9, 9])           # 24 bits, rows padded to 6 bytes
    assert dh.to_rgb(padded, 1, 2, dh.PixelFormat(24, 6, 0xFF0000, 0xFF00, 0xFF, True)) == bytes([3, 2, 1, 6, 5, 4])
    rgb565 = (0b11111_000000_00000).to_bytes(2, "little")
    with pytest.raises(dh.Refusal, match="16 bits"):
        dh.to_rgb(rgb565, 1, 1, dh.PixelFormat(16, 2, 0xF800, 0x7E0, 0x1F, True))
    odd = dh.to_rgb(bytes([0x0F, 0, 0, 0]), 1, 1, dh.PixelFormat(32, 4, 0xF, 0xF0, 0xF00, True))
    assert odd == bytes([255, 0, 0])


def test_post_moves_clicks_types_presses_and_scrolls():
    h = helper()
    ok(h, "post", events=[{"t": "move", "x": 20.7, "y": 9999}, {"t": "down", "b": "left"}, {"t": "up", "b": "left"},
                          {"t": "key_down", "k": "Control_L"}, {"t": "key_down", "k": "a"},
                          {"t": "key_up", "k": "a"}, {"t": "key_up", "k": "Control_L"},
                          {"t": "text", "s": "Hé\tx\n"}, {"t": "scroll", "dx": 2, "dy": -3}])
    s = h.screen.s
    assert s["pointer"] == [20, 799]                                       # held to the screen
    assert ["button", 1, True] in s["events"] and s["typed"].endswith("Hé\tx\n")
    wheel = [e[1] for e in s["events"] if e[0] == "button" and e[2] and e[1] > 3]
    assert wheel == [5, 5, 5, 6, 6]                                        # down 3, left 2 (Scout: positive up/left)
    assert s["keys"] == {} and s["buttons"] == []
    bad = ask(h, "post", events=[{"t": "key_down", "k": "NoSuchKey"}])
    assert not bad["ok"] and bad["code"] == "unsupported"
    bad = ask(h, "post", events=[{"t": "key_down", "k": "Shift_L"}, {"t": "text", "s": "a\x07"}])
    assert not bad["ok"] and bad["code"] == "refused" and h.screen.s["keys"] == {}     # cut short: let go


def test_a_post_past_its_time_is_cut_short_and_lets_go():
    t = [0.0]
    h = helper(clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + 1))
    out = ask(h, "post", events=[{"t": "key_down", "k": "Shift_L"}, {"t": "text", "s": "abc"},
                                 {"t": "text", "s": "def"}], seconds=2)
    assert not out["ok"] and out["code"] == "timeout" and h.screen.s["keys"] == {}


def test_act_presses_types_and_focuses_after_checking_the_element():
    h = helper()
    table = ok(h, "elements")["elements"]
    login, user, pw = by_name(table, "Log in"), by_name(table, "User name"), by_name(table, dh.PASSWORD_LABEL)
    assert ok(h, "act", element=login, action="press") == "ax-press"
    assert h.bus.log["acted"] == [["login", "click"]]
    assert ok(h, "act", element=user, action="type", text="bob") == "ax-insert"
    assert h.bus.log["insert"] == [["user", 3]]
    assert ok(h, "act", element=user, action="focus") == "ax-focus"
    out = ask(h, "act", element=pw, action="type", text="x")
    assert not out["ok"] and out["code"] == "refused"
    lying = {**pw, "password": False}                                       # a table that hid the flag: changed
    out = ask(h, "act", element=lying, action="type", text="x")
    assert not out["ok"] and out["code"] in ("refused", "changed") and h.bus.log["insert"] == [["user", 3]]
    moved = {**login, "rect": [11, 210, 80, 30]}
    out = ask(h, "act", element=moved, action="press")
    assert not out["ok"] and out["code"] == "changed" and out["error"] == b.CHANGED
    del h.bus.tree["nodes"]["login"]
    out = ask(h, "act", element=login, action="press")
    assert not out["ok"] and out["code"] == "gone"
    out = ask(h, "act", element=by_name(table, "Later"), action="press")
    assert not out["ok"] and "disabled" in out["error"]


def test_act_falls_back_to_the_pointer():
    tree = fake_desk.login_tree()
    tree["nodes"]["login"]["actions"] = ["expand"]                          # no press-like action: never action 0
    tree["nodes"]["notes"]["interfaces"] = ["Component", "Text"]            # not editable over accessibility
    tree["nodes"]["notes"]["states"].remove("editable")                     # and it refuses the focus
    h = helper(tree)
    table = ok(h, "elements")["elements"]
    assert ok(h, "act", element=by_name(table, "Log in"), action="press") == "pointer-press"
    assert h.bus.log["acted"] == [] and h.screen.s["pointer"] == [50, 225]  # the centre of (10, 210, 80, 30)
    out = ask(h, "act", element=by_name(table, "Notes"), action="type", text="hi")
    assert not out["ok"] and "did not take the focus" in out["error"]      # keys go only to a field that has it
    assert not h.screen.s["typed"].endswith("hi")
    h.bus.tree["nodes"]["notes"]["states"].append("focused")               # the click gave it the focus
    assert ok(h, "act", element=by_name(table, "Notes"), action="type", text="hi") == "keys-type"
    assert h.screen.s["typed"].endswith("hi")
    assert ok(h, "act", element=by_name(table, "Notes"), action="focus") == "pointer-focus"


def test_act_on_an_element_from_another_connection_reads_the_table_again():
    table = ok(helper(), "elements")["elements"]
    fresh = helper()                                                       # a reconnected helper: no table yet
    assert ok(fresh, "act", element=by_name(table, "Log in"), action="press") == "ax-press"
    out = ask(helper(), "act", element={**by_name(table, "Log in"), "name": "Delete"}, action="press")
    assert not out["ok"] and out["code"] == "changed"


def test_open_takes_links_known_apps_and_known_folders(tmp_path):
    env = tmp_path / "desk-session.json"
    env.write_text(json.dumps({"home": str(tmp_path / "home")}))
    h = helper(env_file=env)
    ok(h, "open", target="https://example.org/a", what="url")
    ok(h, "open", target="Browser", what="app")
    ok(h, "open", target="downloads", what="folder")
    assert h.spawned[0][-1] == "https://example.org/a" and "--force-renderer-accessibility" in h.spawned[0]
    assert h.spawned[1][-1] == "--new-window"
    assert h.spawned[2][-1] == (tmp_path / "home" / "Downloads").as_uri() + "/"
    assert (tmp_path / "home" / "Downloads").is_dir()
    for target, what, code in (("javascript:alert(1)", "url", "refused"), ("xterm", "app", "unsupported"),
                               ("/etc", "folder", "refused"), ("x", "file", "refused")):
        out = ask(h, "open", target=target, what=what)
        assert not out["ok"] and out["code"] == code, out
    assert len(h.spawned) == 3


def test_the_browser_the_helper_opens_shares_the_entrys_profile():
    entry = (ROOT / "deploy" / "desktop" / "desktop-entry").read_text()
    assert '--user-data-dir="$HOME/.chromium"' in entry and "--force-renderer-accessibility" in entry
    assert "/tmp/desk-session.json" in entry and str(dh.ENV_FILE) == "/tmp/desk-session.json"


def test_held_and_release_all_follow_the_x_server():
    h = helper()
    ok(h, "post", events=[{"t": "key_down", "k": "Shift_L"}, {"t": "move", "x": 5, "y": 5},
                          {"t": "down", "b": "right"}])
    assert sorted(ok(h, "held")) == ["Shift_L", "mouse_right"]
    assert sorted(ok(h, "release_all")) == ["Shift_L", "mouse_right"]
    assert ok(h, "held") == [] and ok(h, "release_all") == []


def test_the_protocol_answers_every_line():
    h = helper()
    first = h.handle(b'{"id": 3, "op": "held"}')
    assert first["version"] == dh.PROTOCOL and first["id"] == 3
    assert "version" not in h.handle(b'{"id": 4, "op": "held"}')
    assert h.handle(b"not json")["code"] == "refused"
    assert h.handle(b'{"id": true, "op": "held"}')["code"] == "refused"
    assert h.handle(b'{"id": 5, "op": "format_disk"}')["code"] == "unsupported"
    assert h.handle(b'{"id": 6, "op": "held", "args": [1]}')["code"] == "refused"


def run_serve(h, lines: bytes) -> list[dict]:
    out = io.BytesIO()
    dh.serve(h, io.BytesIO(lines), out)
    return [json.loads(x) for x in out.getvalue().splitlines()]


def test_the_end_of_the_connection_lets_go_of_everything():
    h = helper()
    answers = run_serve(h, b'{"id":1,"op":"post","args":{"events":[{"t":"key_down","k":"Control_L"},'
                           b'{"t":"down","b":"left"}]}}\n\n' + b"x" * (dh.MAX_LINE + 5) + b"\n")
    assert answers[0]["ok"] and answers[1]["code"] == "refused"
    assert h.screen.s["keys"] == {} and h.screen.s["buttons"] == []


def test_the_helper_lets_go_when_killed_with_sigterm_or_its_input_closed(tmp_path):
    env = dict(os.environ, FAKE_DESK_DIR=str(tmp_path))
    for how in ("eof", "term", "hup"):
        p = subprocess.Popen([sys.executable, str(ROOT / "tests" / "fake_desk_helper.py")], env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        p.stdin.write(b'{"id":1,"op":"post","args":{"events":[{"t":"key_down","k":"Shift_L"}]}}\n')
        p.stdin.flush()
        assert json.loads(p.stdout.readline())["ok"]
        assert json.loads((tmp_path / "screen.json").read_text())["keys"]
        if how == "eof":
            p.stdin.close()
        else:
            p.send_signal(signal.SIGTERM if how == "term" else signal.SIGHUP)
        p.wait(20)
        err = p.stderr.read().decode()
        assert json.loads((tmp_path / "screen.json").read_text())["keys"] == {}, how
        assert "let go of 1" in err
        for stream in (p.stdin, p.stdout, p.stderr):
            if not stream.closed:
                stream.close()


def test_the_operation_table_and_the_backend_agree():
    assert dh.PROTOCOL == db.PROTOCOL
    assert {name for name, op in dh.OPERATIONS.items() if op.repeatable} == db.REPEATABLE
    assert set(dh.OPERATIONS) >= {"hello", "capture", "elements", "post", "act", "open", "held", "release_all",
                                  "windows"}
    assert all(op.doc for op in dh.OPERATIONS.values())
    assert set(dh.FOLDERS) == set(c.FOLDERS)                                # every folder Scout may name
    assert dh.CODES == b.CODES


def test_the_helper_never_logs_typed_text(capsys):
    h = helper()
    ok(h, "post", events=[{"t": "text", "s": "typed-secret-words"}])
    table = ok(h, "elements")["elements"]
    ok(h, "act", element=by_name(table, "User name"), action="type", text="more-secret-words")
    err = capsys.readouterr().err
    assert "post" in err and "secret" not in err


# =============================================================================================== the backend

@pytest.fixture
def vm(tmp_path, monkeypatch):
    """A fake VM: ssh runs locally (tests/fake_ssh.py), podman is tests/fake_podman.py with one desktop running,
    and `podman exec -i … desk-helper` runs the real helper on the fakes."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "ssh").symlink_to(ROOT / "tests" / "fake_ssh.py")
    podman = bindir / "podman"
    podman.write_text(f"#!/bin/sh\nexec {sys.executable} {ROOT / 'tests' / 'fake_podman.py'} \"$@\"\n")
    podman.chmod(0o755)
    state = tmp_path / "podman"
    (state / "containers" / "scout-desk-t1" / "Downloads").mkdir(parents=True)
    desk = tmp_path / "desk"
    desk.mkdir()
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setenv("FAKE_PODMAN_DIR", str(state))
    monkeypatch.setenv("FAKE_DESK_DIR", str(desk))
    host = Host(name="vm", kind="ssh", address="vm", user="scout")
    made: list = []

    def backend(**kw):
        lines: list = []
        bk = db.VMDesktopBackend(db.helper_command(host, "scout-desk-t1"), connect_timeout=20,
                                 tap=lambda way, line: lines.append((way, line)), **kw)
        bk.lines = lines
        made.append(bk)
        return bk

    class VM:
        pass
    v = VM()
    v.tmp, v.state, v.desk, v.host, v.backend, v.bin = tmp_path, state, desk, host, backend, bindir
    v.screen = lambda: json.loads((desk / "screen.json").read_text()) if (desk / "screen.json").exists() else {}
    yield v
    for bk in made:
        bk.close()


def test_the_helper_command_keeps_scouts_ssh_options():
    host = Host(name="vm", kind="ssh", address="-oProxyCommand=x", user=None, identity_file="~/.ssh/k")
    argv = db.helper_command(host, "scout-desk-t1")
    from scout.browser import hosts
    assert argv[0] == "ssh" and argv[1:1 + len(hosts.SSH_OPTS)] == hosts.SSH_OPTS
    assert "IdentitiesOnly=yes" in argv and argv[argv.index("--") + 1] == "-oProxyCommand=x"
    assert argv[-1] == "podman exec -i scout-desk-t1 desk-helper"


def test_every_backend_method_through_ssh(vm):
    bk = vm.backend()
    assert bk.platform == "linux" and bk.disposable is True
    r = bk.capture(10)
    assert r.ok and (r.value.width, r.value.height) == (1280, 800)
    again = bk.capture(10)
    assert again.ok and again.value is r.value                              # unchanged: the same frame, no pixels
    assert '"unchanged":true' in bk.lines[-1][1] and "png_b64" not in bk.lines[-1][1]
    els = bk.elements(10)
    assert els.ok and bk.partial is None
    table = {e.name: e for e in els.value}
    assert table[dh.PASSWORD_LABEL].password and table[dh.PASSWORD_LABEL].value is None
    assert table["Notes"].role == "entry multi line"
    assert bk.act(table["Log in"], "press", None, 10).value == "ax-press"
    assert bk.act(table["User name"], "type", "bob", 10).ok
    assert bk.act(table["User name"], "focus", None, 10).ok
    assert bk.post([ev.MouseMove(30.4, 40.6), ev.MouseDown("left"), ev.MouseUp("left"), ev.KeyDown("ctrl"),
                    ev.KeyDown("a"), ev.KeyUp("a"), ev.KeyUp("ctrl"), ev.Text("hi"), ev.Scroll(0, -2)], 10).ok
    s = vm.screen()
    assert s["pointer"] == [30, 40] and s["typed"].endswith("hi") and s["keys"] == {}
    assert [0xFFE3, True] in [e[1:] for e in s["events"] if e[0] == "key"]   # ctrl → Control_L
    assert bk.post([ev.KeyDown("shift")], 10).ok
    assert bk.held(10).value == ["shift"]
    assert bk.release_all(10).value == ["shift"] and bk.held(10).value == []
    assert bk.open("https://example.org/", "url", 10).ok and bk.open("downloads", "folder", 10).ok
    assert bk.open("chromium", "app", 10).ok
    assert len((vm.desk / "spawned.jsonl").read_text().splitlines()) == 3
    capturer = cap.Capturer(bk, timeout=10)
    first, second = capturer.grab(), capturer.grab()
    assert capturer.changed(first, second) == (False, 0.0)                  # C5 sees an unchanged screen at once
    w = bk.windows(10)
    assert w.ok and w.value[0]["title"] == "Fixture"
    assert bk.post([ev.KeyDown("insert")], 10).ok                           # Insert exists on Linux


def test_a_key_the_linux_desktop_lacks_is_refused_before_the_wire(vm, monkeypatch):
    bk = vm.backend()
    from scout.computer import keys
    assert keys.platform_name("insert", "linux") == "Insert" and keys.platform_name("insert", "macos") is None
    monkeypatch.setattr(db.keytable, "platform_name", lambda k, p: None)
    r = bk.post([ev.KeyDown("a")], 10)
    assert not r.ok and r.code == "unsupported" and not any('"post"' in line for _, line in bk.lines)


def test_a_password_fields_text_never_crosses_the_wire(vm):
    bk = vm.backend()
    table = {e.name: e for e in bk.elements(10).value}
    assert not bk.act(table[dh.PASSWORD_LABEL], "type", "x", 10).ok                # the seam refuses first
    bk.act(table["User name"], "type", "hello", 10)
    bk.capture(10)
    bk.held(10)
    wire = "\n".join(line for _, line in bk.lines)
    assert SECRET not in wire and "inside the password field" not in wire
    bus = json.loads((vm.desk / "bus.json").read_text())
    assert "pw" not in bus["text"] and "pwinner" not in bus["text"]
    wire = bk.wire                                                          # kept: close() lets go of it
    wait_for(lambda: any("capture" in line for line in wire.stderr), what="the helper's log to arrive")
    bk.close()
    assert wire.stderr and SECRET not in "\n".join(wire.stderr)


def test_a_call_past_its_timeout_fails_and_its_late_answer_is_dropped(vm):
    tree = fake_desk.login_tree()
    tree["nodes"]["notes"]["hang"] = 1.5
    (vm.desk / "tree.json").write_text(json.dumps(tree))
    bk = vm.backend()
    assert bk.held(10).ok
    r = bk.elements(0.3)
    assert not r.ok and r.code == "timeout"
    r = bk.held(10)                                                          # waits behind the slow walk, then answers
    assert r.ok and r.value == []
    wait_for(lambda: bk.wire.dropped >= 1, what="the late answer to be dropped")
    assert bk.capture(float("inf")).code == "failed"                         # the seam wants a finite timeout


def test_a_lost_connection_with_a_key_held_is_reconnected_once_and_nothing_stays_down(vm):
    bk = vm.backend()
    assert bk.post([ev.KeyDown("shift"), ev.MouseDown("left")], 10).ok
    assert sorted(vm.screen()["keys"].values()) == ["Shift_L"] and vm.screen()["buttons"] == [1]
    bk.wire.proc.kill()                                                     # the ssh process dies
    bk.wire.proc.wait(10)
    r = bk.held(10)                                                         # reconnected; the new helper let go first
    assert r.ok and r.value == [] and bk.reconnects == 1
    assert vm.screen()["keys"] == {} and vm.screen()["buttons"] == []


def test_an_action_cut_by_a_lost_connection_is_not_run_again(vm):
    bk = vm.backend()
    assert bk.post([ev.KeyDown("shift")], 10).ok
    (vm.desk / "die").write_text("post")                                    # the helper dies on the next post
    r = bk.post([ev.Text("abc")], 10)
    assert not r.ok and "not run again" in r.error and bk.reconnects == 1
    s = vm.screen()
    assert "abc" not in s["typed"] and s["keys"] == {}                      # let go by the new helper's hello
    (vm.desk / "die").write_text("capture")                                 # a read is sent again
    r = bk.capture(10)
    assert r.ok and bk.reconnects == 2


def test_a_helper_of_another_version_is_refused_with_the_fix(vm):
    (vm.desk / "version").write_text("99")
    r = vm.backend().capture(10)
    assert not r.ok and r.code == "unsupported" and "version 99" in r.error and "open it again" in r.error


def test_a_missing_accessibility_bus_is_an_error_and_the_rest_still_works(vm):
    (vm.desk / "noaccess").touch()
    bk = vm.backend()
    r = bk.elements(10)
    assert not r.ok and r.code == "unsupported" and "accessibility bus is missing" in r.error and "fix:" in r.error
    assert bk.capture(10).ok and bk.post([ev.MouseMove(1, 1)], 10).ok
    assert bk.accessibility is False


def test_connection_failures_name_the_cause_and_the_fix(vm):
    import shutil
    shutil.rmtree(vm.state / "containers" / "scout-desk-t1")
    r = vm.backend().capture(10)
    assert not r.ok and r.code == "gone" and "container is gone" in r.error and "desktop_open" in r.error
    (vm.bin / "podman").unlink()
    r = vm.backend().held(10)
    assert not r.ok and "podman is not installed" in r.error and "setup.sh" in r.error


def test_every_failure_recognises_its_example_and_is_not_hidden():
    for f in db.FAILURES:
        assert f.example and db.explain(f.example) is f, f.name
        assert f.code in b.CODES and f.fix


def test_held_names_come_back_in_the_key_tables_names():
    assert db.neutral_name("Control_R") == "ctrl" and db.neutral_name("Super_L") == "cmd"
    assert db.neutral_name("Return") == "enter" and db.neutral_name("minus") == "-"
    assert db.neutral_name("mouse_left") == "mouse_left" and db.neutral_name("XF86AudioMute") == "x11:XF86AudioMute"


# =============================================================================================== the whole path

def test_parse_driver_backend_helper(vm):
    bk = vm.backend()
    shot = bk.capture(10).value
    table = b.table(bk.elements(10).value)
    user = next(e for e in table.values() if e.name == "User name")
    login = next(e for e in table.values() if e.name == "Log in")
    pw = next(e for e in table.values() if e.name == dh.PASSWORD_LABEL)
    turn = c.parse(f'type #{user.id} "carol"\npress #{login.id}\nclick 100 120\nscroll 640 400 0 200',
                   coords="pixels", size=(shot.width, shot.height), elements=table)
    assert not turn.refused
    result = Driver(bk, ApprovalPolicy("auto"), sleep=lambda s: None).run(turn.runnable, shot.mapping)
    assert result.ok, result.text()
    bus = json.loads((vm.desk / "bus.json").read_text())
    assert ["user", 5] in bus["insert"] and ["login", "click"] in bus["acted"]
    s = vm.screen()
    assert [100, 120] in [e[1:] for e in s["events"] if e[0] == "move"] and s["keys"] == {} and s["buttons"] == []
    refused = c.parse(f'type #{pw.id} "nope"', coords="pixels", size=(shot.width, shot.height), elements=table)
    out = Driver(bk, ApprovalPolicy("auto"), sleep=lambda s: None).run(refused.runnable, shot.mapping)
    assert not out.ok and SECRET not in "\n".join(line for _, line in bk.lines)
    assert "nope" not in vm.screen()["typed"]


# =============================================================================================== the image

def test_the_containerfile_copies_every_file_the_hash_covers():
    folder = desktop.DESKTOP_DIR
    spec = (folder / "Containerfile").read_text()
    copied = set(re.findall(r"^COPY\s+(\S+)", spec, re.M))
    assert copied == set(desktop.IMAGE_FILES) - {"Containerfile"}
    present = {p.name for p in folder.iterdir() if p.is_file()}
    assert present == set(desktop.IMAGE_FILES) | set(desktop.NOT_IN_IMAGE), present
    assert all(os.access(folder / n, os.X_OK) for n in desktop.EXECUTABLE)
    with tarfile.open(fileobj=io.BytesIO(desktop.image_tar())) as tar:
        assert sorted(tar.getnames()) == sorted(desktop.IMAGE_FILES)
        assert tar.getmember("desk-helper").mode == 0o755
    setup = (ROOT / "deploy" / "browser-vm" / "setup.sh").read_text()
    assert all(n in setup for n in desktop.IMAGE_FILES) and "scout.desktop.hash" in setup


def test_the_hash_follows_the_files(tmp_path):
    for n in desktop.IMAGE_FILES:
        (tmp_path / n).write_bytes((desktop.DESKTOP_DIR / n).read_bytes())
    assert desktop.image_hash(tmp_path) == desktop.image_hash()
    (tmp_path / "desk-helper").write_bytes(b"#!/bin/sh\n")
    assert desktop.image_hash(tmp_path) != desktop.image_hash()


def builds(vm) -> list:
    log = vm.state / "builds.log"
    return log.read_text().splitlines() if log.exists() else []


def test_a_missing_or_old_image_is_built_once(vm):
    said: list[str] = []
    assert desktop.image_state(vm.host)[0] == "missing"
    assert desktop.ensure_image(vm.host, said.append) == "missing"
    assert len(builds(vm)) == 1 and json.loads(builds(vm)[0])[-1] == sorted(desktop.IMAGE_FILES)
    assert desktop.image_state(vm.host)[0] == "current"
    assert "building it on the VM" in said[0] and "no sudo" in said[0] and "built in" in said[1]
    assert desktop.ensure_image(vm.host, said.append) == "current" and len(builds(vm)) == 1
    (vm.state / "image").write_text("0" * 64)
    state, detail = desktop.image_state(vm.host)
    assert state == "old" and "000000000000" in detail
    desktop.ensure_image(vm.host, said.append)
    assert len(builds(vm)) == 2 and desktop.image_state(vm.host)[0] == "current"


@pytest.mark.parametrize("says, cause", [
    ("E: Unable to locate package gir1.2-atspi-2.0", "not in Debian"),
    ("Error: writing blob: no space left on device", "disk is full"),
    ("Err:1 http://deb.debian.org bookworm InRelease Temporary failure resolving 'deb.debian.org'",
     "could not download"),
    ("cannot set up namespace using newuidmap: exit status 1", "rootless podman"),
    ("something else entirely", "exit 1"),
])
def test_a_failed_build_names_the_cause_and_the_fix(vm, monkeypatch, says, cause):
    monkeypatch.setenv("FAKE_PODMAN_BUILD_FAIL", says)
    with pytest.raises(desktop.DesktopImageError, match="fix:") as e:
        desktop.ensure_image(vm.host, lambda s: None)
    assert cause in str(e.value)
    assert desktop.image_state(vm.host)[0] == "missing"


def test_no_podman_is_named(vm):
    (vm.bin / "podman").unlink()
    with pytest.raises(desktop.DesktopImageError, match="setup.sh"):
        desktop.image_state(vm.host)


def test_the_live_check_and_the_fixture_compile():
    import py_compile
    for f in (ROOT / "scripts" / "desktop_check.py", ROOT / "deploy" / "desktop" / "fixture_app.py"):
        py_compile.compile(str(f), doraise=True)
    src = (ROOT / "scripts" / "desktop_check.py").read_text()
    assert not re.search(r'\[\s*"ssh"', src)                               # ssh only through Scout's own helpers


def test_the_image_checks_ssh_keeps_scouts_options(monkeypatch):
    from scout.browser import hosts
    seen = []

    def record(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, desktop.image_hash().encode(), b"")
    monkeypatch.setattr(desktop.subprocess, "run", record)
    host = Host(name="vm", kind="ssh", address="-oProxyCommand=x", user="scout", identity_file="~/.ssh/k")
    assert desktop.image_state(host)[0] == "current"
    desktop.build_image(host)
    for argv in seen:
        assert argv[0] == "ssh" and argv[1:1 + len(hosts.SSH_OPTS)] == hosts.SSH_OPTS
        assert argv[argv.index("--") + 1] == "scout@-oProxyCommand=x" and "IdentitiesOnly=yes" in argv
