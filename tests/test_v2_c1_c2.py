"""V2 C1 (command lines) and C2 (planned events and the backend seam), ported from Freefall's design.

C1: every verb parses into its typed command, every limit holds at its edge, every rejection names the line and what
was expected, and a turn with a malformed line runs nothing. C2: every command planned and run against the fake
backend, a dry run posts nothing, whatever is held is let go on every failure path, the mapping round-trips.
Offline; nothing here posts a real OS event (only the fake backend is used)."""

from __future__ import annotations

import dataclasses
import threading

import pytest

from scout import hints, vision_coords
from scout.computer import backend as be
from scout.computer import commands as c
from scout.computer import events as ev
from scout.computer import keys
from scout.computer.fake import FakeBackend, blank_png
from scout.vision import png_size

W, H = 1280, 800


class El:
    """An element table entry as the parser sees it (C2's `Element` has the same `enabled`)."""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled


TABLE = {3: El(), 4: El(enabled=False), 12: El()}


def one(line: str, **kw) -> c.Command:
    kw.setdefault("elements", TABLE)
    turn = c.parse(line, **kw)
    assert turn.ok, turn.reasons()
    assert len(turn.commands) == 1
    return turn.commands[0]


def refused(line: str, **kw) -> str:
    kw.setdefault("elements", TABLE)
    turn = c.parse(line, **kw)
    assert not turn.commands and len(turn.refused) == 1, (turn.commands, turn.refused)
    assert turn.runnable == []
    return turn.refused[0].text()


# ----------------------------------------------------------------------------------------------- every verb (C1)
@pytest.mark.parametrize("line, kind, check", [
    ("move 10 20", c.Move, lambda x: x.at == c.Point(10, 20, "grid")),
    ("click 10 20", c.Click, lambda x: (x.button, x.count) == ("left", 1)),
    ("click 10 20 right x2", c.Click, lambda x: (x.button, x.count) == ("right", 2)),
    ("click 10 20 middle", c.Click, lambda x: x.button == "middle"),
    ("rightclick 10 20", c.Click, lambda x: x.button == "right"),
    ("double 10 20", c.Double, lambda x: x.at.x == 10),
    ("doubleclick 10 20", c.Double, lambda x: x.at.y == 20),
    ("drag 1 2 300 400", c.Drag, lambda x: (x.start.x, x.end.y) == (1, 400)),
    ("scroll 500 500 0 360", c.Scroll, lambda x: (x.dx, x.dy) == (0, 360)),
    ("scroll 500 500 -120 -5", c.Scroll, lambda x: (x.dx, x.dy) == (-120, -5)),
    ('type "hello"', c.Type, lambda x: x.typed == "hello" and not x.submits),
    ("type 'it'", c.Type, lambda x: x.typed == "it"),
    ('type “smart”', c.Type, lambda x: x.typed == "smart"),
    ("press `", c.Press, lambda x: x.keys == ("`",)),
    ("hold ,", c.Hold, lambda x: x.key == ","),
    ("release ,", c.Release, lambda x: x.key == ","),
    ("press ctrl+,", c.Press, lambda x: x.keys == ("ctrl", ",")),
    ('press enter', c.Press, lambda x: x.keys == ("enter",) and x.submits),
    ('press ctrl+shift+t', c.Press, lambda x: x.keys == ("ctrl", "shift", "t") and not x.submits),
    ('press Control + Shift + T', c.Press, lambda x: x.keys == ("ctrl", "shift", "t")),
    ('press cmd++', c.Press, lambda x: x.keys == ("cmd", "+")),
    ('press ctrl+enter', c.Press, lambda x: x.submits),
    ('hotkey alt+f4', c.Press, lambda x: x.keys == ("alt", "f4")),
    ("hold shift", c.Hold, lambda x: x.key == "shift"),
    ("hold return", c.Hold, lambda x: x.key == "enter" and x.submits),
    ("release shift", c.Release, lambda x: x.key == "shift"),
    ("release all", c.Release, lambda x: x.key == "all"),
    ("hold mouse", c.HoldMouse, lambda x: x.button == "left"),
    ("hold mouse right", c.HoldMouse, lambda x: x.button == "right"),
    ("release mouse", c.ReleaseMouse, lambda x: x.button == "left"),
    ("release mouse middle", c.ReleaseMouse, lambda x: x.button == "middle"),
    ("wait 500", c.Wait, lambda x: x.ms == 500),
    ("wait 500ms", c.Wait, lambda x: x.ms == 500),
    ("wait 2s", c.Wait, lambda x: x.ms == 2000),
    ("wait 1.5s", c.Wait, lambda x: x.ms == 1500),
    ("sleep 0", c.Wait, lambda x: x.ms == 0),
    ("inspect 10 20 100 50", c.Inspect, lambda x: x.rect == c.Rect(10, 20, 100, 50, "grid") and not x.acts),
    ('open "Firefox"', c.Open, lambda x: (x.kind, x.target) == ("app", "Firefox") and not x.url),
    ('open "Downloads"', c.Open, lambda x: (x.kind, x.target) == ("folder", "downloads")),
    ('open "https://example.org/a?b=1"', c.Open, lambda x: x.url and x.kind == "url"),
    ("copy 10 20 100 50", c.Copy, lambda x: x.rect.w == 100),
    ('point "the Apply button"', c.PointAt, lambda x: x.description == "the Apply button" and not x.acts),
    ("done", c.Done, lambda x: x.summary == "" and not x.acts),
    ('done "saved the file"', c.Done, lambda x: x.summary == "saved the file"),
    ('finish "ok"', c.Done, lambda x: x.summary == "ok"),
    ('note "the dialog is slow"', c.Note, lambda x: x.note == "the dialog is slow" and not x.acts),
    ("press #3", c.ElementPress, lambda x: x.element_id == 3 and x.element is TABLE[3]),
    ("click #12", c.ElementPress, lambda x: x.element_id == 12),
    ('type #3 "abc"', c.ElementType, lambda x: (x.element_id, x.typed) == (3, "abc") and not x.submits),
    ('type #3 "abc\\n"', c.ElementType, lambda x: x.submits),
    ("focus #3", c.ElementFocus, lambda x: x.element_id == 3),
    ("focus #4", c.ElementFocus, lambda x: x.element_id == 4),          # focusing a disabled element is allowed
])
def test_every_verb_parses_into_its_command(line, kind, check):
    cmd = one(line)
    assert type(cmd) is kind
    assert check(cmd)
    assert cmd.line == 1 and cmd.raw == (cmd.shown() if cmd.hides_text else c.clean(line))
    again = one(cmd.text())                 # the canonical line parses to the same command, element forms too
    assert again == cmd and again.text() == cmd.text()


def test_every_table_entry_is_reachable_and_documented():
    produced = {type(one(line)) for line in (
        "press #3", 'type #3 "a"', "focus #3", "hold mouse", "release mouse", "move 1 1", "click 1 1",
        "double 1 1", "drag 1 1 2 2", "scroll 1 1 0 1", 'type "a"', "press a", "hold a", "release a", "wait 1",
        "inspect 1 1 1 1", 'open "x"', "copy 1 1 8 8", 'point "x"', "done", 'note "x"')}
    assert produced == {v.produces for v in c.VERBS}
    for v in c.VERBS:
        assert v.syntax and v.produces.verb


def test_the_models_habits_are_accepted():
    for line in ("- click 10 20", "* click 10 20", "1. click 10 20", "2) click 10 20", "`click 10 20`",
                 "click(10, 20)", "click 10,20", "CLICK 10 20", "> click 10 20"):
        assert one(line).text() == "click 10 20 left", line
    assert one("- `click 10 20`").text() == "click 10 20 left"
    assert one("``click 10 20``").text() == "click 10 20 left"
    assert one("type “smart”").typed == "smart"
    assert one('type: "colon"').typed == "colon"


def test_blank_fence_and_comment_lines_are_skipped_and_not_counted():
    text = "```\n\n# first the field\nclick 1 1\n// then\n```text\n" + "\n".join(["wait 1"] * 5) + "\n```"
    turn = c.parse(text)
    assert turn.ok and len(turn.commands) == 6
    assert [x.line for x in turn.commands] == [4, 7, 8, 9, 10, 11]
    crlf = c.parse("click 1 1\r\nwait 1\r\n")
    assert crlf.ok and [x.text() for x in crlf.commands] == ["click 1 1 left", "wait 1"]


# -------------------------------------------------------------------------------------------- coordinates (C1)
def test_coordinates_are_kept_in_the_models_convention_and_checked_against_its_range():
    assert set(vision_coords.CONVENTIONS) == {"grid", "pixels"}
    assert one("click 1000 1000").at == c.Point(1000, 1000, "grid")
    assert one("click 0 0", coords="grid", size=(W, H)).at.coords == "grid"
    px = one("click 1279 799", coords="pixels", size=(W, H))
    assert px.at == c.Point(1279, 799, "pixels")                 # not converted: C2's mapping does that
    assert one("move 12.5 7.25").at == c.Point(12.5, 7.25, "grid")
    for line in ("click 1001 5", "click 5 1001", "click -1 5", "drag 1 1 2000 2", "scroll 1200 1 0 5",
                 "inspect 1001 1 5 5", "copy -3 1 10 10", "move 5 5.0.1"):
        assert "off the screenshot" in refused(line) or "number" in refused(line), line
    for line in ("click 1280 5", "click 5 800", "drag 0 0 1280 0"):
        assert "off the screenshot" in refused(line, coords="pixels", size=(W, H)), line
    assert "the 0-1000 grid" in refused("click 1001 5")
    assert "the 1280x800 screen" in refused("click 1280 5", coords="pixels", size=(W, H))


def test_booleans_and_other_non_numbers_are_never_coordinates():
    for bad in (True, False, None, "5", float("nan"), float("inf")):
        with pytest.raises(c.Bad):
            c.Point(bad, 5, "grid")
        with pytest.raises(c.Bad):
            c.Rect(1, 1, bad, 5, "grid")
    with pytest.raises(ValueError):
        c.Point(1, 1, "inches")
    for line in ("click true 5", "click 5 False", "move one two", "click 0x10 5", "click 1e3 5", "move 5"):
        assert "expected" in refused(line), line


def test_parse_needs_a_size_for_pixels_and_a_known_convention():
    with pytest.raises(ValueError, match="size"):
        c.parse("click 1 1", coords="pixels")
    with pytest.raises(ValueError, match="positive integers"):
        c.parse("click 1 1", coords="pixels", size=(True, 800))
    with pytest.raises(ValueError, match="unknown vision coordinate convention"):
        c.parse("click 1 1", coords="fractions")


# ------------------------------------------------------------------------------------------------- limits (C1)
def test_six_lines_a_turn_the_seventh_is_refused_and_the_first_six_still_parse():
    turn = c.parse("\n".join(f"wait {n}" for n in range(1, 10)))
    assert c.MAX_LINES == 6
    assert [x.ms for x in turn.commands] == [1, 2, 3, 4, 5, 6]
    assert [r.line for r in turn.refused] == [7, 8, 9]
    assert {r.kind for r in turn.refused} == {"limit"}
    assert "more than 6 lines" in turn.refused[0].reason
    assert len(turn.runnable) == 6                       # the limit does not stop the first six
    exactly = c.parse("\n".join(["wait 1"] * 6))
    assert exactly.ok and len(exactly.runnable) == 6


def test_wait_is_at_most_ten_seconds():
    assert one(f"wait {c.MAX_WAIT_MS}").ms == 10_000
    assert one("wait 10s").ms == 10_000
    for line in ("wait 10001", "wait 10.1s", "wait 11s", "wait -1", "wait", "wait 5 minutes", "wait 2m"):
        assert "expected: wait" in refused(line), line
    assert "at most 10000 ms" in refused("wait 10001")


def test_type_is_at_most_two_thousand_characters_after_escapes():
    assert len(one('type "' + "a" * c.MAX_TYPE_CHARS + '"').typed) == 2000
    assert "longer than 2000" in refused('type "' + "a" * 2001 + '"')
    assert len(one('type "' + "\\n" * 2000 + '"').typed) == 2000      # \n is one character
    assert "longer than 2000" in refused('type #3 "' + "b" * 2001 + '"')


def test_the_click_drag_and_scroll_ranges():
    assert one("click 1 1 x3").count == 3
    assert "x1 to x3" in refused("click 1 1 x4")
    assert "x1 to x3" in refused("click 1 1 x0")
    assert "unknown click option" in refused("click 1 1 sideways")
    assert one(f"scroll 1 1 {c.MAX_SCROLL} -{c.MAX_SCROLL}").dy == -c.MAX_SCROLL
    assert "up to" in refused(f"scroll 1 1 0 {c.MAX_SCROLL + 1}")
    assert "expected 4 numbers" in refused("scroll 1 1 5")
    assert "expected 4 numbers" in refused("drag 1 1 2")
    assert one("drag 0 0 1000 1000").end == c.Point(1000, 1000, "grid")


def test_rectangles_and_the_other_named_limits():
    assert "positive" in refused("inspect 5 5 0 1")
    assert "at least 8" in refused("copy 5 5 7 20")
    assert one("copy 5 5 8 8").rect.h == 8
    assert "longer than 200" in refused('point "' + "p" * 201 + '"')
    assert "longer than 200" in refused('open "' + "o" * 201 + '"')
    assert "longer than 500" in refused('note "' + "n" * 501 + '"')
    assert "longer than 500" in refused('done "' + "d" * 501 + '"')
    assert "no element #0" in refused("press #0")
    assert "expected #N" in refused("press #1234567")


# --------------------------------------------------------------------------------------------- strings (C1)
def test_quoted_strings_and_their_escapes():
    assert one(r'type "a\nb\tc \"q\" \'s\' \\ \x"').typed == 'a\nb\tc "q" \'s\' \\ \\x'
    assert one("type 'single \"inner\"'").typed == 'single "inner"'
    assert "closing quote" in refused('type "never closed')
    assert "after the closing quote" in refused('type "a" "b"')
    assert "in quotes" in refused("type hello")
    assert "is empty" in refused('type ""')
    assert "control character" in refused('type "a\rb"')
    assert "control character" in refused('type "a\x00b"')
    assert "control character" in refused('type "a b"')     # a line separator is never a raw line break
    assert "one line" in refused(r'point "a\nb"')
    assert "one line" in refused(r'open "a\nb"')
    assert "is empty" in refused('note "  "')


def test_a_line_break_in_typed_text_is_submit_like():
    assert one(r'type "hello\n"').submits
    assert not one('type "hello"').submits
    assert one(r'type #3 "x\ny"').submits
    assert one("press enter").submits and one("press return").submits and not one("press tab").submits


def test_open_takes_an_http_link_an_app_name_or_a_known_folder_only():
    for target in ("Firefox", "Text Editor", "Notes.app", "LibreOffice_Calc", "gnome-terminal", "Café"):
        assert (one(f'open "{target}"').kind, one(f'open "{target}"').target) == ("app", target)
    for target in ("https://example.org", "http://localhost:8080/x", "https://example.org/a%20b?q=1#top"):
        assert (one(f'open "{target}"').kind, one(f'open "{target}"').target) == ("url", target)
    for target, folder in (("Downloads", "downloads"), ("home", "home"), ("Home Folder", "home"),
                           ("Movies", "videos"), ("photos", "pictures")):
        assert (one(f'open "{target}"').kind, one(f'open "{target}"').target) == ("folder", folder)
    assert set(c.FOLDERS) == {"home", "desktop", "documents", "downloads", "pictures", "music", "videos"}


@pytest.mark.parametrize("target, why", [
    # paths, flags, UNC paths and drives: never a path from the model
    ("~/Downloads", "never a path"), ("/home/u/Documents", "never a path"), ("/Applications/Safari.app", "path"),
    ("../etc", "path"), ("..", "holds .."), ("a..b", "holds .."), (".hidden", "starts with a dot"),
    ("\\\\server\\share", "never a path"), ("C:\\Windows", "not a C: link"), ("-a Safari", "hyphen"),
    ("--args x", "hyphen"), ("Safari --new", "hyphen"), ("calc;rm", "only letters"), ("a&b", "only letters"),
    ("$(id)", "only letters"), ("Notepad++", "only letters"),
    # other schemes
    ("file:///etc/passwd", "file: link"), ("javascript:alert(1)", "javascript: link"), ("ssh://host", "ssh: link"),
    ("mailto:a@b.c", "mailto: link"), ("data:text/html,x", "data: link"), ("smb://srv/share", "smb: link"),
    ("vscode://x", "vscode: link"), ("localhost:8080", "localhost: link"),
    # http(s) links Freefall's open_links.py refuses, and sitematch's host rule
    ("https://user@example.org", "plain host"), ("https://u:p@example.org", "plain host"),
    ("https:///nohost", "plain host"), ("https:", "plain host"), ("https://exa mple.org", "plain http"),
    ("http://a\\b.org", "plain http"), ('https://a.org/\\"x', "plain http"), ("https://a.org/<x>", "plain http"),
    ("https://a.org/>", "plain http"), ("https://a.org/%zz", "plain http"), ("https://a.org/%4", "plain http"),
    ("https://a.org/%0a", "plain http"), ("https://a.org/%00", "plain http"), ("https://a.org:0/", "plain host"),
    ("https://a.org:/", "plain host"), ("https://a.org:99999/", "does not parse"), ("https://a.org:x/", "parse"),
    ("https://%61.org/", "plain host"),
])
def test_open_refuses_paths_flags_and_other_schemes_with_the_reason(target, why):
    msg = refused(f'open "{target}"')
    assert why in msg and "expected: open" in msg, msg


# --------------------------------------------------------------------------------------------- elements (C1)
def test_element_lines_need_the_table_shown_this_turn():
    assert "no element table this turn" in refused("press #3", elements=None)
    assert "no element #9 in the table" in refused("press #9")
    assert "is disabled" in refused("press #4")
    assert "is disabled" in refused('type #4 "x"')
    assert "nothing after #N" in refused("press #3 x2")
    assert "nothing after #N" in refused("focus #3 now")
    assert "in quotes" in refused("type #3 hello")
    assert "expected #N" in refused("focus 3")
    assert one("type #3 'a'").typed == "a"


# ------------------------------------------------------------------------------------------- rejections (C1)
def test_an_unknown_verb_is_refused_with_the_line_and_what_is_expected():
    msg = refused("tap 10 20")
    assert msg.startswith("line 1 ('tap 10 20'): unknown verb 'tap'") and "a line is one of: " in msg
    assert "did you mean click" in refused("clik 10 20")
    assert "unknown verb" in refused("Now I will click the button")        # prose is not a command
    assert "unknown verb" in refused("click1 2 3")
    assert "unknown verb" in refused("rm -rf /")
    assert "unknown verb" in refused("say \"hi\"")                          # Freefall's voice verb is not ported


def test_a_malformed_line_anywhere_means_nothing_in_the_turn_runs():
    turn = c.parse("click 1 1\npress entr\ntype \"x\"")
    assert len(turn.commands) == 2 and len(turn.refused) == 1
    assert turn.refused[0].line == 2 and turn.refused[0].kind == "malformed"
    assert turn.runnable == []
    assert "line 2 ('press entr')" in turn.reasons()[0]


# -------------------------------------------------------------------------------------------------- keys (C1)
def test_the_key_table_covers_modifiers_function_keys_arrows_named_keys_and_characters():
    kinds = {k.kind for k in keys.KEYS}
    assert kinds == set(keys.KINDS)
    for name in ("ctrl", "shift", "alt", "cmd", "f1", "f12", "up", "down", "left", "right", "enter", "tab",
                 "space", "escape", "backspace", "delete", "home", "end", "pageup", "pagedown", "a", "z", "0",
                 "-", "/"):
        assert keys.lookup(name).name == name
    for alias, name in (("Control", "ctrl"), ("command", "cmd"), ("super", "cmd"), ("win", "cmd"),
                        ("option", "alt"), ("⌥", "alt"), ("return", "enter"), ("esc", "escape"),
                        ("arrowleft", "left"), ("pgdn", "pagedown"), ("del", "delete"), ("minus", "-"),
                        ("A", "a"), ("F5", "f5")):
        assert keys.lookup(alias).name == name, alias


def test_every_key_names_every_platform():
    for k in keys.KEYS:
        assert set(k.on) == set(keys.PLATFORMS), k.name
        assert k.kind in keys.KINDS
    assert keys.platform_name("cmd", "macos") == "cmd"
    assert keys.platform_name("cmd", "linux") == "Super_L"          # one name, a per-platform meaning
    assert keys.platform_name("super", "linux") == "Super_L"
    assert keys.platform_name("alt", "macos") == "option"
    assert keys.platform_name("alt", "linux") == "Alt_L"
    assert keys.platform_name("enter", "linux") == "Return"
    assert keys.platform_name("backspace", "macos") == "delete"
    assert keys.platform_name("delete", "macos") == "forwarddelete"
    assert keys.platform_name("insert", "macos") is None             # no such key there
    with pytest.raises(ValueError, match="unknown platform"):
        keys.platform_name("a", "amiga")


def test_chords_and_unknown_keys():
    assert [k.name for k in keys.parse_chord("ctrl+shift+t")] == ["ctrl", "shift", "t"]
    assert [k.name for k in keys.parse_chord("+")] == ["+"]
    assert [k.name for k in keys.parse_chord("shift")] == ["shift"]
    for bad, why in (("a+b", "not a chord"), ("t+ctrl", "not a chord"), ("ctrl+ctrl+a", "twice"),
                     ("ctrl++a", "empty key"), ("ctrl+", "empty key"), ("", "missing")):
        with pytest.raises(keys.KeyNameError, match=why):
            keys.parse_chord(bad)
    with pytest.raises(keys.KeyNameError, match="did you mean enter"):
        keys.lookup("entr")
    with pytest.raises(keys.KeyNameError, match="did you mean.*escape"):
        keys.lookup("escpe")
    assert "did you mean" in refused("press ctrl+shft+t")
    assert "one key" in refused("hold ctrl+a")
    assert "one key" in refused("release a b")
    assert "unknown key" in refused("hold hyperdrive")
    assert "mouse button" in refused("hold mouse sideways")


# =============================================================================================================== C2
# Every command planned and run against the fake backend; a dry run posts nothing; whatever is held is let go on
# every failure path; the mapping round-trips. Nothing posts a real OS event: only the fake backend is used.


FIELD = be.Element(3, "text", "Search", value="old", rect=(100, 100, 200, 30))
BUTTON = be.Element(12, "button", "Send", rect=(400, 100, 80, 30))
OFF = be.Element(4, "button", "Off", enabled=False, rect=(500, 100, 80, 30))
SECRET = be.Element(7, "password", "Password", value="hunter2", rect=(100, 200, 200, 30), password=True)
ELEMENTS = [FIELD, BUTTON, OFF, SECRET]


def fake(**kw) -> FakeBackend:
    kw.setdefault("elements", list(ELEMENTS))
    return FakeBackend(W, H, **kw)


def turn(text: str, f: FakeBackend, coords: str = "pixels") -> list[c.Command]:
    t = c.parse(text, coords=coords, size=(f.frame.width, f.frame.height), elements=be.table(f.table.values()))
    assert t.ok, t.reasons()
    return t.runnable


def run(text: str, f: FakeBackend | None = None, coords: str = "pixels", **kw) -> tuple[be.TurnResult, FakeBackend]:
    f = f or fake()
    kw.setdefault("sleep", lambda s: None)
    result = be.Executor(f, **kw).run(turn(text, f, coords), f.frame.mapping)
    return result, f


def kinds(events) -> list[str]:
    return [e.describe() for e in events]


# --------------------------------------------------------------------------------------------- mapping (C2)
def test_the_mapping_round_trips_for_every_pixel_including_retina_and_offset_screens():
    cases = [ev.Mapping.identity(W, H),
             ev.Mapping(1280, 800, (0, 0, 2560, 1600)),                     # a downscaled screenshot
             ev.Mapping(1440, 900, (0, 0, 1440, 900), scale=2.0),           # Retina: points, 2 device pixels each
             ev.Mapping(1440, 900, (-1920, -200, 2880, 1800), scale=1.0),   # a secondary display left of the main
             ev.Mapping(997, 613, (13.5, 7.25, 2003, 1187))]
    for m in cases:
        for px in list(range(0, m.shot_w, 37)) + [m.shot_w - 1]:
            for py in list(range(0, m.shot_h, 41)) + [m.shot_h - 1]:
                sx, sy = m.to_screen(px, py)
                assert m.to_shot(sx, sy) == (px, py), (m, px, py)
                assert m.from_device(*m.to_device(sx, sy)) == pytest.approx((sx, sy))
        assert m.to_shot(m.region[0] - 1, m.region[1]) is None
        assert m.to_shot(m.region[0] + m.region[2], m.region[1]) is None
    retina = cases[2]
    assert retina.to_screen(0, 0) == (0.5, 0.5) and retina.to_device(0.5, 0.5) == (1.0, 1.0)
    assert cases[1].to_screen(0, 0) == (1.0, 1.0) and cases[1].to_screen(1279, 799) == (2559.0, 1599.0)
    with pytest.raises(ev.PlanError):
        cases[0].to_screen(W, 0)
    with pytest.raises(ev.PlanError):
        cases[0].to_screen(-1, 0)
    for bad in ((0, 800, (0, 0, 1, 1)), (W, H, (0, 0, 0, 5)), (True, H, (0, 0, 1, 1))):
        with pytest.raises(ValueError):
            ev.Mapping(*bad)


def test_the_convention_is_read_through_vision_coords():
    m = ev.Mapping(W, H, (0, 0, 2 * W, 2 * H))
    grid = c.Point(1000, 1000, "grid")
    assert m.shot_pixels(grid) == vision_coords.to_pixels("grid", 1000, 1000, W, H) == (W - 1, H - 1)
    assert m.point(c.Point(500, 500, "grid")) == m.to_screen(*vision_coords.to_pixels("grid", 500, 500, W, H))
    assert m.point(c.Point(10, 20, "pixels")) == (21.0, 41.0)
    with pytest.raises(ev.PlanError):
        m.shot_pixels(c.Point(W, 5, "pixels"))
    assert m.shot_rect(c.Rect(0, 0, 1000, 1000, "grid")) == (0, 0, W, H)              # the whole frame
    assert m.shot_rect(c.Rect(1200, 700, 500, 500, "pixels")) == (1200, 700, 80, 100)    # clipped (C5)


# --------------------------------------------------------------------------------------------- planning (C2)
def test_every_command_plans_its_events_as_a_pure_function():
    m = ev.Mapping(W, H, (0, 0, 2 * W, 2 * H))        # screen pixels are twice the screenshot's
    one_ = lambda line: ev.plan(one(line, coords="pixels", size=(W, H)), m)            # noqa: E731
    assert kinds(one_("move 10 20")) == ["mouse_move 21.0 41.0"]
    assert kinds(one_("click 10 20")) == ["mouse_move 21.0 41.0", "mouse_down left", "mouse_up left"]
    assert kinds(one_("click 10 20 right x2")) == ["mouse_move 21.0 41.0"] + ["mouse_down right", "mouse_up right"] * 2
    assert kinds(one_("double 10 20")) == ["mouse_move 21.0 41.0"] + ["mouse_down left", "mouse_up left"] * 2
    drag = one_("drag 0 0 100 0")
    assert kinds(drag[:3]) == ["mouse_move 1.0 1.0", "mouse_down left", "wait 50"]
    assert len(drag) == 3 + ev.DRAG_STEPS + 1 and drag[-2] == ev.MouseMove(201.0, 1.0) and drag[-1] == ev.MouseUp()
    assert kinds(one_("scroll 10 20 0 360")) == ["mouse_move 21.0 41.0", "scroll 0 -9"]
    assert kinds(one_("scroll 10 20 120 -5")) == ["mouse_move 21.0 41.0", "scroll -3 1"]
    assert [ev.scroll_lines(p) for p in (0, 1, -1, 59, -60, 100, -100)] == [0, -1, 1, -1, 2, -2, 2]
    typed = one_('type "secret words"')
    assert typed == [ev.Text("secret words")] and kinds(typed) == ["text 12 chars"]      # never the text itself
    assert "secret" not in repr(typed)
    assert kinds(one_("press ctrl+shift+t")) == ["key_down ctrl", "key_down shift", "key_down t", "key_up t",
                                                "key_up shift", "key_up ctrl"]
    assert kinds(one_("hold shift")) == ["key_down shift"]
    assert kinds(one_("release shift")) == ["key_up shift"]
    assert one_("release all") == [ev.ReleaseAll()]
    assert kinds(one_("hold mouse right")) == ["mouse_down right"]
    assert kinds(one_("release mouse")) == ["mouse_up left"]
    assert kinds(one_("wait 300")) == ["wait 300"]
    assert kinds(one_('open "Firefox"')) == ['open app "Firefox"']
    assert one_('open "downloads"') == [ev.Open("downloads", "folder")]
    assert kinds(one_("press #3")) == ["element press #3"]
    assert kinds(one_("focus #3")) == ["element focus #3"]
    assert kinds(one_('type #3 "abc"')) == ["element type #3 (3 chars)"]
    for line in ("inspect 1 1 5 5", "copy 1 1 8 8", 'point "the button"', "done", 'note "n"'):
        assert one_(line) == [], line
    grid = ev.plan(one("click 500 500"), ev.Mapping.identity(W, H))
    assert grid[0] == ev.MouseMove(*ev.Mapping.identity(W, H).to_screen(640, 400))       # 0–1000 → pixel 640, 400
    with pytest.raises(ev.PlanError, match="mapping"):
        ev.plan(one("click 1 1"), None)
    assert ev.plan(one('type "x"'), None) == [ev.Text("x")]          # only pointer lines need the mapping


def test_every_event_kind_is_listed_and_described():
    assert {e.kind for e in ev.EVENTS} == {"mouse_move", "mouse_down", "mouse_up", "key_down", "key_up", "text",
                                           "scroll", "wait", "element", "open", "release_all"}
    for cls in ev.EVENTS:
        assert cls.kind and isinstance(cls.posts_input, bool)


def test_held_state_lets_go_where_the_button_went_down():
    h = ev.Held()
    for e in (ev.MouseMove(10, 72), ev.MouseDown(), ev.MouseMove(70, 74), ev.KeyDown("ctrl"), ev.KeyDown("shift")):
        h.apply(e)
    assert h.names() == ["ctrl", "shift", "mouse_left"]
    assert h.let_go_events() == [ev.MouseMove(10, 72), ev.MouseUp(), ev.KeyUp("shift"), ev.KeyUp("ctrl")]
    assert h.release_events() == [ev.MouseUp(), ev.KeyUp("shift"), ev.KeyUp("ctrl")]
    h.apply(ev.MouseUp())
    assert h.let_go_events() == [ev.KeyUp("shift"), ev.KeyUp("ctrl")]
    h.clear()
    assert h.empty and h.let_go_events() == []


# ---------------------------------------------------------------------------------------------- dry run (C2)
def test_a_dry_run_prints_the_planned_events_and_posts_nothing():
    f = fake()
    out: list[str] = []
    cmds = turn('click 10 20\ntype "hunter2 is not here!"\npress #12\nhold shift\nopen "Firefox"\nwait 50', f)
    result = be.Executor(f).run(cmds, f.frame.mapping, dry=True, write=out.append)
    assert f.posted == [] and f.calls == [] and f.acted == [] and f.opened == [] and f.released == []
    assert [r.status for r in result.lines] == ["planned"] * 6
    assert out[0] == "line 1: click 10 20 left → mouse_move 10.5 20.5; mouse_down left; mouse_up left"
    assert out[1] == "line 2: type (20 chars) → text 20 chars"
    assert "hunter2" not in "\n".join(out)
    assert out[2] == "line 3: press #12 → element press #12"
    printed: list[str] = []
    be.dry_run(turn("click 1 1", f), f.frame.mapping, write=printed.append)
    assert printed and f.calls == []
    assert be.dry_run(turn("click 1 1", f), None, write=None).lines[0].status == "failed"


# ------------------------------------------------------------------------------- every command on the fake (C2)
def test_every_command_runs_against_the_fake():
    # the field typed into has focus (with nothing focused and a password field on screen, typing is refused)
    result, f = run('move 10 20\nclick 10 20\ndouble 30 40\nscroll 50 60 0 120\ntype "hi"\npress ctrl+a',
                    fake().focus(3))
    assert result.ok and [r.status for r in result.lines] == ["done"] * 6
    assert kinds(f.posted) == ["mouse_move 10.5 20.5", "mouse_move 10.5 20.5", "mouse_down left", "mouse_up left",
                               "mouse_move 30.5 40.5", "mouse_down left", "mouse_up left", "mouse_down left",
                               "mouse_up left", "mouse_move 50.5 60.5", "scroll 0 -3", "text 2 chars",
                               "key_down ctrl", "key_down a", "key_up a", "key_up ctrl"]
    assert f.state.empty and result.released == []

    slept: list[float] = []
    result, f = run("drag 0 0 100 0\nwait 250\nhold mouse\nmove 5 5\nrelease mouse", sleep=slept.append)
    assert result.ok and slept == [0.05, 0.25]
    assert f.posted[-1] == ev.MouseUp() and f.state.empty

    result, f = run('press #12\nfocus #3\ntype #3 "abc"\nopen "Firefox"\nopen "https://example.org"\ndone "ok"')
    assert result.ok
    assert f.acted == [("press", 12, None), ("focus", 3, None), ("type", 3, "abc")]
    assert f.opened == [("app", "Firefox"), ("url", "https://example.org")]
    assert f.table[3].value == "oldabc" and f.table[3].focused
    assert [r.status for r in result.lines][-1] == "no-input"

    result, f = run('inspect 1 1 5 5\ncopy 1 1 8 8\npoint "the Send button"\nnote "slow"\ndone')
    assert result.ok and {r.status for r in result.lines} == {"no-input"} and f.posted == []

    result, f = run("click 500 500", coords="grid")
    assert f.posted[0] == ev.MouseMove(*f.frame.mapping.to_screen(640, 400))


def test_hold_and_release_within_a_turn_and_release_all():
    result, f = run("hold shift\nclick 10 10\nrelease shift")
    assert result.ok and kinds(f.posted)[0] == "key_down shift" and kinds(f.posted)[-1] == "key_up shift"
    assert f.released == [] and result.released == []
    result, f = run("hold ctrl\nhold mouse right\nrelease all\nclick 1 1")
    assert result.ok and f.released == [["ctrl", "mouse_right"]] and f.state.empty


def test_nothing_stays_held_between_turns():
    result, f = run("move 10 10\nhold shift\nhold mouse\nmove 50 50")
    assert result.ok
    assert result.released == ["shift", "mouse_left"] and f.state.empty
    assert f.posted[-3:] == [ev.MouseMove(10.5, 10.5), ev.MouseUp(), ev.KeyUp("shift")]
    result, f = run("hold shift\nrelease shift")
    assert result.released == [] and f.released == []        # nothing held: nothing to let go


# ------------------------------------------------------------------------------------- refusals at execution (C2)
def prepared(text: str, f: FakeBackend | None = None) -> tuple[list[c.Command], FakeBackend]:
    """The commands the model wrote against the table it was shown; the caller may change the fake afterwards."""
    f = f or fake()
    return turn(text, f), f


def execute(cmds: list[c.Command], f: FakeBackend, **kw) -> be.TurnResult:
    kw.setdefault("sleep", lambda s: None)
    return be.Executor(f, **kw).run(cmds, f.frame.mapping)


def no_text_typed(f: FakeBackend) -> bool:
    return not any(isinstance(e, ev.Text) for e in f.posted) and not any(a[0] == "type" for a in f.acted)


def test_typing_into_a_password_field_is_refused_whatever_the_line_says():
    denials: list[tuple[str, str]] = []
    result, f = run('type #7 "hunter2"', on_denial=lambda g, r: denials.append((g, r)))
    assert result.lines[0].status == "refused" and "password field" in result.lines[0].detail
    assert no_text_typed(f)
    assert denials and denials[0][0] == "password" and denials[0][0] in hints.GATES
    assert "hunter2" not in repr(denials)
    # plain typing while the focused field is a password field
    f = fake()
    f.table[7] = dataclasses.replace(SECRET, focused=True)
    result, f = run('type "hunter2"', f)
    assert result.lines[0].status == "refused" and no_text_typed(f)
    # focusing the password field first, then typing, in one turn
    result, f = run('focus #7\ntype "x"')
    assert [r.status for r in result.lines] == ["done", "refused"] and no_text_typed(f)
    # a field that became a password field after the model read the table
    cmds, f = prepared('type #3 "x"')
    f.table[3] = dataclasses.replace(FIELD, password=True)
    result = execute(cmds, f)
    assert result.lines[0].status == "refused" and no_text_typed(f)
    # the seam itself refuses, whoever calls it, and so does the fake
    assert fake().act(SECRET, "type", "x").code == "refused"
    assert be.Element(1, "password", value="hunter2", password=True).value is None
    assert "hunter2" not in repr(SECRET)


def test_plain_typing_is_refused_when_the_focused_field_cannot_be_checked():
    for script in (lambda f: f.fail("elements"), lambda f: f.time_out("elements")):
        f = fake()
        script(f)
        result, f = run('type "x"', f)
        assert result.lines[0].status in ("refused", "timeout") and "cannot be checked" in result.lines[0].detail
        assert no_text_typed(f)


@pytest.mark.parametrize("fields", [{"name": "Delete"}, {"role": "link"}, {"rect": (0, 0, 10, 10)},
                                    {"enabled": False}, {"password": True}])
def test_acting_on_an_element_that_changed_is_refused(fields):
    # changed between the table the model saw and the executor's own check
    cmds, f = prepared("press #12")
    f.table[12] = dataclasses.replace(BUTTON, **fields)
    result = execute(cmds, f)
    assert (result.lines[0].status, result.lines[0].detail) == ("refused", be.CHANGED) and f.acted == []
    # changed between the executor's check and the moment of acting: the backend's own re-check
    cmds, f = prepared("press #12")
    f.change(12, when="before-act", **fields)
    result = execute(cmds, f)
    assert (result.lines[0].status, result.lines[0].detail) == ("refused", be.CHANGED) and f.acted == []


def test_an_element_that_is_gone_or_only_changed_its_value():
    cmds, f = prepared("press #12")
    del f.table[12]
    result = execute(cmds, f)
    assert result.lines[0].status == "refused" and "gone; read the table again" in result.lines[0].detail
    cmds, f = prepared('type #3 "x"')
    f.table[3] = dataclasses.replace(FIELD, value="the app changed it")
    assert execute(cmds, f).ok                        # a new value is the same element: typing changes values


# ------------------------------------------------------------------------------------ release on every failure (C2)
HOLDING = "move 10 10\nhold shift\nhold mouse\nmove 60 60\n"      # four posts; the button went down at 10.5, 10.5


@pytest.mark.parametrize("script, tail, status", [
    (lambda f: f.fail("post", after=4), "click 20 20", "failed"),
    (lambda f: f.time_out("post", after=4), "click 20 20", "timeout"),
    (lambda f: f.raise_in("post", after=4), "click 20 20", "failed"),
    (lambda f: f.fail_after(1, after=4), "press ctrl+a", "failed"),
    (lambda f: f.fail("act"), "press #12", "failed"),
    (lambda f: f.time_out("act"), "press #12", "timeout"),
    (lambda f: f.raise_in("act"), "press #12", "failed"),
    (lambda f: f.fail("open"), 'open "Firefox"', "failed"),
    (lambda f: f.time_out("open"), 'open "Firefox"', "timeout"),
    (lambda f: f.fail("elements"), 'type "x"', "refused"),
    (lambda f: f.time_out("elements"), "press #12", "timeout"),
    (lambda f: f.change(12, when="before-act", name="Other"), "press #12", "refused"),
    (lambda f: None, 'type #7 "pw"', "refused"),
])
def test_whatever_is_held_is_let_go_on_every_failure_path(script, tail, status):
    f = fake()
    script(f)
    result, f = run(HOLDING + tail, f)
    assert [r.status for r in result.lines] == ["done"] * 4 + [status], [r.text() for r in result.lines]
    assert f.state.empty
    assert {"shift", "mouse_left"} <= set(result.released) and result.release_error is None
    ups = [i for i, e in enumerate(f.posted) if e == ev.MouseUp()]
    backs = [i for i, e in enumerate(f.posted) if e == ev.MouseMove(10.5, 10.5)]
    assert ups and f.posted[-1] in (ev.KeyUp("shift"), ev.KeyUp("ctrl"), ev.MouseUp())
    if tail != "press ctrl+a":          # (a post cut short: the backend let go itself, where the pointer was)
        assert backs and backs[-1] < ups[-1]          # the button went back where it went down before it went up


def test_a_line_that_cannot_be_planned_still_lets_go():
    cmds, f = prepared(HOLDING.strip())
    cmds.append(c.Click(at=c.Point(5000, 5, "pixels"), line=5))      # the parser refuses it; built by hand
    result = execute(cmds, f)
    assert result.lines[-1].status == "failed" and "off" in result.lines[-1].detail
    assert f.state.empty and set(result.released) == {"shift", "mouse_left"}


def test_an_interrupt_inside_the_backend_still_lets_go():
    cmds, f = prepared(HOLDING + "click 20 20")
    f.raise_in("post", KeyboardInterrupt(), after=4)
    with pytest.raises(KeyboardInterrupt):
        execute(cmds, f)
    assert f.state.empty and f.released


def test_a_stop_ends_the_turn_and_lets_go():
    stop = threading.Event()
    result, f = run("hold ctrl\nwait 500\nclick 1 1", stop=stop, sleep=lambda s: stop.set())
    assert [r.status for r in result.lines] == ["done", "stopped", "skipped"]
    assert result.stopped and f.state.empty and result.released == ["ctrl"]
    assert not any(isinstance(e, ev.MouseDown) for e in f.posted)
    early = threading.Event()
    early.set()
    result, f = run("click 1 1", stop=early)
    assert result.lines[0].status == "stopped" and f.posted == []
    real = threading.Event()                                 # the real wait wakes up on the stop
    threading.Timer(0.05, real.set).start()
    cmds, f = prepared("hold shift\nwait 5000")
    result = be.Executor(f, stop=real).run(cmds, f.frame.mapping)
    assert result.lines[-1].status == "stopped" and f.state.empty


def test_the_turn_deadline_is_a_timeout_and_lets_go():
    now = [0.0]
    cmds, f = prepared("hold alt\nclick 1 1")
    real_post = f._post

    def slow_post(events, timeout):
        now[0] += 100.0                                     # every post takes the whole turn
        return real_post(events, timeout)
    f._post = slow_post
    result = execute(cmds, f, clock=lambda: now[0], turn_timeout=10)
    assert [r.status for r in result.lines] == ["done", "timeout"]
    assert f.state.empty and result.released == ["alt"]
    result, f = run("wait 9000", turn_timeout=5)
    assert result.lines[0].status == "timeout"


def test_when_release_all_fails_the_releases_are_posted_and_a_double_failure_is_reported():
    cmds, f = prepared("hold shift")
    cmds.append(c.Click(at=c.Point(5000, 5, "pixels"), line=2))
    f.fail("release_all")
    result = execute(cmds, f)
    assert result.release_error is None and f.posted[-1] == ev.KeyUp("shift") and f.state.empty
    cmds, f = prepared("hold shift")
    cmds.append(c.Click(at=c.Point(5000, 5, "pixels"), line=2))
    f.fail("release_all").fail("post", after=1)
    result = execute(cmds, f)
    assert result.release_error and "release all" in result.release_error and not result.ok
    result, f = run("hold shift\nrelease all", fake().fail("release_all").fail("post", after=1))
    assert result.lines[-1].status == "failed" and "release all did not go through" in result.lines[-1].detail


def test_a_backend_that_raises_or_answers_wrongly_never_raises_past_the_seam():
    f = fake().raise_in("capture").raise_in("elements").raise_in("held")
    for r in (f.capture(), f.elements(), f.held()):
        assert not r.ok and "failed" in r.error
    assert f.capture().ok and isinstance(f.capture().value, be.Frame)
    assert not f.capture(timeout=0).ok and not f.post([], timeout=True).ok
    assert f.post([ev.Wait(5)]).code == "refused"          # only input events are posted; the executor waits
    assert f.act(FIELD, "smash").code == "refused"
    assert f.posted == []

    class Wrong(FakeBackend):
        def _capture(self, timeout):
            return "not a frame"

        def _held(self, timeout):
            raise TimeoutError("hung")
    w = Wrong()
    assert not w.capture().ok and "not what the seam expects" in w.capture().error
    assert w.held().code == "timeout"


def test_the_fake_frame_and_its_mapping():
    f = FakeBackend(800, 600, region=(0, 0, 1600, 1200), scale=2.0)
    frame = f.capture().value
    assert png_size(frame.png) == (800, 600) and png_size(blank_png(3, 2)) == (3, 2)
    assert frame.mapping == ev.Mapping(800, 600, (0, 0, 1600, 1200), 2.0)


def test_a_new_backend_is_one_class():
    abstract = {n for n in vars(be.Backend) if getattr(getattr(be.Backend, n), "__isabstractmethod__", False)}
    assert abstract == {"_capture", "_elements", "_post", "_act", "_open", "_held", "_release_all"}
    with pytest.raises(TypeError):
        be.Backend()


# =========================================================================================== review fixes (C1, C2)
# F1: nothing stays held on any path.
def test_probe_a_an_interrupt_part_way_through_a_post_still_lets_go_of_what_it_pressed():
    """The backend pressed ctrl and was interrupted before it answered; release all fails too: the executor still
    knows ctrl may be down and posts its key-up."""
    for held_fails in (False, True):
        cmds, f = prepared("hold ctrl\nclick 1 1")
        real_post = f._post

        def interrupted(events, timeout, real_post=real_post, f=f):
            if not f.posted:                                 # the first post: ctrl goes down, then the interrupt
                real_post(events, timeout)
                raise KeyboardInterrupt
            return real_post(events, timeout)
        f._post = interrupted
        f.fail("release_all")
        if held_fails:
            f.fail("held", times=5)
        with pytest.raises(KeyboardInterrupt):
            execute(cmds, f)
        assert f.state.empty, (held_fails, f.state)
        assert f.posted[-1] == ev.KeyUp("ctrl")


def test_probe_b_a_failed_release_is_not_forgotten_and_is_tried_again():
    """`release all` fails twice and its fallback post once: shift is still let go at the end of the turn."""
    f = fake().fail("release_all", times=2).fail("post", after=1)
    result, f = run("hold shift\nrelease all", f)
    assert result.lines[-1].status == "failed" and "release all did not go through" in result.lines[-1].detail
    assert f.state.empty and result.release_error is None and result.released == ["shift"]
    # every way of letting go fails: the error is reported, shift stays known as held, and the next turn lets go
    # of it before anything else runs
    f = fake().fail("release_all", times=3).fail("post", after=1, times=2)
    ex = be.Executor(f, sleep=lambda s: None)
    result = ex.run(turn("hold shift\nrelease all", f), f.frame.mapping)
    assert result.release_error and "release all" in result.release_error and not result.ok
    assert "letting go failed" in result.text() and ex.held.keys == ["shift"]
    result = ex.run(turn("click 1 1", f), f.frame.mapping)
    assert result.ok and f.state.empty and ex.held.empty
    assert f.posted.index(ev.KeyUp("shift")) < f.posted.index(ev.MouseDown())
    # still failing at the next turn: nothing in it runs
    f = fake().fail("release_all", times=9).fail("post", after=1, times=9)
    ex = be.Executor(f, sleep=lambda s: None)
    ex.run(turn("hold shift", f), f.frame.mapping)
    result = ex.run(turn("click 1 1", f), f.frame.mapping)
    assert [r.status for r in result.lines] == ["skipped"] and result.release_error
    assert not any(isinstance(e, ev.MouseDown) for e in f.posted)


def test_probe_c_what_the_backend_says_it_holds_is_released_and_a_failure_is_never_hidden():
    # the backend holds ctrl, which the executor never pressed (another client, an earlier crash): release all
    # fails, so the executor posts ctrl's key-up from what the backend reports
    f = fake().fail("release_all")
    f.state.apply(ev.KeyDown("ctrl"))
    result, f = run("click 1 1", f)
    assert f.state.empty and result.release_error is None and "ctrl" in result.released
    # release all fails and the backend cannot say what is held: that is reported, never treated as nothing held
    f = fake().fail("held", times=2).fail("release_all")
    result, f = run("click 1 1", f)
    assert result.release_error and "what is held" in result.release_error and not result.ok
    # a name the backend reports that no release event can name is an error, after the others went up
    f = fake().fail("release_all")
    f.state.apply(ev.KeyDown("shift"))
    f.state.apply(ev.KeyDown("hyperkey"))
    result, f = run("click 1 1", f)
    assert f.state.keys == ["hyperkey"] and "shift" in result.released
    assert result.release_error and "no release event names" in result.release_error
    # a release all failure is quiet only when the backend says nothing is held and nothing is known
    f = fake().fail("held").fail("release_all")
    result, f = run("click 1 1", f)
    assert result.release_error is None and result.ok


def test_a_failed_move_back_is_reported_on_its_own():
    f = fake().fail("act").fail("post", after=4)          # the 5th post is the move back before the release
    result, f = run(HOLDING + "press #12", f)
    assert result.lines[-1].status == "failed"
    assert result.back_error and result.release_error is None and not result.ok
    assert f.state.empty and "moving the held button back failed" in result.text()


# F2: keys are never glued from spaces.
@pytest.mark.parametrize("line", ["press ctrl+alt+d e l", "press alt+f 4", "press d e l", "press e n t e r",
                                  "press ctrl + shift + t a", "press page up"])
def test_spaces_inside_a_key_name_are_refused(line):
    assert "space inside a key name" in refused(line)


def test_spaces_around_a_plus_are_allowed():
    assert one("press Control + Shift + T").keys == ("ctrl", "shift", "t")
    assert one("press cmd + +").keys == ("cmd", "+")
    assert one("press  enter ").keys == ("enter",)


# F4: typed text is never in a result, a refusal, a dry run line or a turn's text.
def test_typed_text_never_appears_in_any_result_refusal_or_dry_run():
    secret = "hunter2-Zq9"
    seen: list[str] = []
    # refusals of the parser
    for line in (f'type "{secret}" extra', f'type "{secret}', f'type "{secret}\x00"', f'type "{secret}' + "x" * 2001
                 + '"', f'write #4 "{secret}"', f'type #99 "{secret}"', f'typ "{secret}"', f'tpye #3 "{secret}"',
                 f'type "{secret} "'):
        t = c.parse(line, elements=TABLE)
        assert t.refused, line
        seen += [r.text() for r in t.refused] + [repr(r) for r in t.refused]
    many = c.parse("\n".join(["wait 1"] * 6 + [f'type "{secret}"']))
    seen += many.reasons() + [repr(many)]
    # commands, the executor's results, the dry run
    f = fake()
    cmds = turn(f'type "{secret}"\ntype #3 "{secret}"\ntype #7 "{secret}"', f)
    seen += [repr(x) for x in cmds] + [x.raw for x in cmds] + [x.shown() for x in cmds]
    for text in (f'type "{secret}"\ntype #3 "{secret}"', f'type #7 "{secret}"\ntype "{secret}"',
                 f'focus #7\ntype "{secret}"'):
        result, _ = run(text)
        seen += [result.text(), repr(result)] + [r.text() for r in result.lines]
    out: list[str] = []
    dry = be.dry_run(cmds, f.frame.mapping, write=out.append)
    seen += out + [dry.text(), repr(dry)]
    f2 = fake().fail("post")
    result, _ = run(f'type "{secret}"', f2)
    seen += [result.text(), repr(result)]
    assert seen and not [s for s in seen if secret in s or "hunter2" in s]


# F5: no control character or separator anywhere on a line.
@pytest.mark.parametrize("line", ["click 1 1 press enter", "move 1\x0b2", "wait 5\x0c", "click 1\r1",
                                  "press ctrl\x85+a", "click 1 1", 'type "a\\ b"', 'type "a\\\x0bb"',
                                  "# a comment click 1 1", "\x0c", "click\xa01 1", "press ​ctrl+a"])
def test_a_control_character_or_separator_anywhere_is_refused(line):
    msg = refused(line)
    assert "control character" in msg, msg


def test_a_tab_between_words_and_a_trailing_cr_are_fine():
    assert one("click\t1\t1").text() == "click 1 1 left"
    assert c.parse("click 1 1\r").ok
    assert "control character" in refused('type "a\tb"')            # a raw tab inside typed text is written \t


# F7: smart quotes are outer quotes only; inside, every character stays.
def test_smart_quotes_are_kept_inside_strings():
    assert one('type "Say “hello”"').typed == "Say “hello”"
    assert one('type "don’t"').typed == "don’t"
    assert one("type ‘single’").typed == "single"
    assert one('note "it’s “quoted”"').note == "it’s “quoted”"
    assert one('open "https://example.org/don’t"').target == "https://example.org/don’t"
    assert "closing quote" in refused('type “mismatched"')
    assert "after the closing quote" in refused("type 'it''")


# F8: the mapping validates what it is given; rectangles span the whole frame.
def test_the_mapping_refuses_non_finite_and_boolean_values():
    nan, inf = float("nan"), float("inf")
    for region in ((nan, 0, 10, 10), (0, inf, 10, 10), (True, 0, 10, 10), (0, 0, 10, -1), (0, 0, nan, 10),
                   (0, 0, 10), "abcd"):
        with pytest.raises(ValueError):
            ev.Mapping(10, 10, region)
    for scale in (nan, inf, True, 0, -2.0, "2"):
        with pytest.raises(ValueError):
            ev.Mapping(10, 10, (0, 0, 10, 10), scale)
    m = ev.Mapping.identity(W, H)
    for p in ((True, 0), (nan, 0), (0, inf), ("1", 0)):
        with pytest.raises(ev.PlanError):
            m.to_screen(*p)
        with pytest.raises(ev.PlanError):
            m.to_shot(*p)


def test_rectangles_map_over_the_whole_screenshot(monkeypatch):
    m = ev.Mapping(W, H, (0, 0, 2 * W, 2 * H))
    assert m.shot_rect(c.Rect(0, 0, 1000, 1000, "grid")) == (0, 0, W, H)
    assert m.shot_rect(c.Rect(500, 500, 500, 500, "grid")) == (W // 2, H // 2, W // 2, H // 2)
    assert m.shot_rect(c.Rect(0, 0, W, H, "pixels")) == (0, 0, W, H)
    assert m.shot_rect(c.Rect(10, 20, 5, 6, "pixels")) == (10, 20, 5, 6)
    assert m.shot_rect(c.Rect(1000, 1000, 5, 5, "grid")) == (W - 1, H - 1, 1, 1)
    for w, h in ((0, 5), (5, 0), (-1, 5)):
        with pytest.raises(ev.PlanError, match="positive"):
            m.shot_rect(c.Rect(1, 1, w, h, "grid"))
    for conv in vision_coords.CONVENTIONS.values():
        assert conv.bounds is not None, conv.name           # the bounds come from scout/vision_coords.py
    frac = dataclasses.replace(vision_coords.CONVENTIONS["grid"], name="frac", bounds=None)
    monkeypatch.setitem(vision_coords.CONVENTIONS, "frac", frac)
    with pytest.raises(ev.PlanError, match="no bounds"):
        m.shot_rect(c.Rect(1, 1, 5, 5, "frac"))


# F9: the seam checks timeouts, values and events, and never raises.
def test_the_seam_checks_timeouts_values_and_events():
    f = fake()
    for t in (float("inf"), float("nan"), -1, 0, True, "5", None):
        assert not f.capture(timeout=t).ok and "finite positive timeout" in f.capture(timeout=t).error
    for events in (None, "mouse", 5, [None], [ev.MouseMove(float("nan"), 1)], [ev.KeyDown("hyperdrive")],
                   [ev.KeyDown("Control")], [ev.MouseDown("side")], [ev.Text(5)], [ev.Scroll(1.5, 0)],
                   [ev.Scroll(True, 0)], [ev.Open("Firefox")], [ev.ReleaseAll()]):
        r = f.post(events)
        assert not r.ok and r.code == "refused", events
    assert f.posted == [] and f.post((ev.KeyDown("ctrl"), ev.KeyUp("ctrl"))).ok

    class Wrong(FakeBackend):
        def _capture(self, timeout):
            return be.Result("not a frame")                 # an ok Result with the wrong value

        def _elements(self, timeout):
            return be.Result([1, 2])

        def _held(self, timeout):
            return be.Result(error=None, value=[5])

        def _act(self, element, action, text, timeout):
            return be.Result(object())
    w = Wrong()
    for r in (w.capture(), w.elements(), w.held(), w.act(FIELD, "press")):
        assert not r.ok and "not what the seam expects" in r.error
    assert not f.act(FIELD, "type").ok and not f.act(FIELD, "press", "x").ok
    for target, what in (("/etc", "app"), ("file:///etc", "url"), ("Documents", "app"), ("/tmp", "folder"),
                         ("Firefox", "path"), (5, "app")):
        assert f.open(target, what).code == "refused", (target, what)
    assert f.opened == [] and f.open("downloads", "folder").ok and f.opened == [("folder", "downloads")]


# F10: ASCII digits only; no Unicode look-alike is a key.
@pytest.mark.parametrize("line", ["click ١٠ ٢٠", "move ١ 1", "press #١٢", "wait ٥", "click 1 1 x٢", "scroll 1 1 0 ٣",
                                  "press K", "press ａ", "hold Α", "1٫ click 1 1"])
def test_only_ascii_digits_and_exact_key_symbols(line):
    assert refused(line)


def test_key_symbols_from_the_table_still_work():
    assert one("press ⌘+a").keys == ("cmd", "a")
    assert one("hold ⌥").key == "alt" and one("press ↑").keys == ("up",)


# F11: one button and one count a click.
def test_a_click_takes_one_button_and_one_count():
    assert "one button" in refused("click 1 1 left right")
    assert "one count" in refused("click 1 1 x2 x3")
    assert "no other button" in refused("rightclick 1 1 left")
    assert one("rightclick 1 1 right x2").text() == "click 1 1 right x2"
    assert one("click 1 1 x2 middle").text() == "click 1 1 middle x2"


# F13: the fake's and the executor's edges.
def test_the_fake_and_executor_edges():
    for bad in (-1, True, 1.5):
        with pytest.raises(ValueError):
            fake().fail_after(bad)
        with pytest.raises(ValueError):
            fake().fail("post", times=bad)
    off = be.Element(4, "button", "Off", enabled=False, rect=(500, 100, 80, 30))
    assert fake().act(off, "press").code == "refused"
    assert fake().act(off, "focus").ok
    now = [0.0]
    cmds, f = prepared("wait 0")
    ex = be.Executor(f, clock=lambda: now[0], turn_timeout=10, sleep=lambda s: None)
    real = ex._remaining
    ex._remaining = lambda: 0.0                              # the turn's time is exactly spent
    result = ex.run(cmds, f.frame.mapping)
    assert result.lines[0].status == "timeout"
    ex._remaining = real


# ================================================================================= last fixes (C1, C2: N1 to N7)
# N1: a failed check of what is held is always reported.
def test_n1_a_held_check_that_fails_after_a_failed_release_all_is_always_reported():
    """ctrl is down in the backend (the executor never pressed it); release all and held() fail: shift's key-up goes
    out, but nothing can confirm ctrl is up, so the turn says letting go failed."""
    f = fake().fail("release_all").fail("held", times=2)
    f.state.apply(ev.KeyDown("ctrl"))
    result, f = run("hold shift", f)
    assert not result.ok and result.release_error and "what is held" in result.release_error
    assert f.state.keys == ["ctrl"]                         # the fake still holds it: the error was not hidden


# N2: a turn never starts while a release is pending.
def test_n2_a_failed_release_of_what_only_the_backend_held_is_let_go_before_the_next_turn_runs():
    f = fake().fail("release_all").fail("post", after=1)    # the click goes out; the key-up for ctrl fails
    f.state.apply(ev.KeyDown("ctrl"))
    ex = be.Executor(f, sleep=lambda s: None)
    first = ex.run(turn("click 1 1", f), f.frame.mapping)
    assert first.release_error and first.released == [] and ex.held.empty and f.state.keys == ["ctrl"]
    second = ex.run(turn("click 2 2", f), f.frame.mapping)
    downs = [i for i, e in enumerate(f.posted) if isinstance(e, ev.MouseDown)]
    assert len(downs) == 2 and f.posted.index(ev.KeyUp("ctrl")) < downs[1]
    assert second.ok and "ctrl" in second.released and f.state.empty


def test_n2_a_turn_runs_nothing_while_letting_go_still_fails():
    f = fake().fail("release_all", times=9).fail("held", times=9)
    ex = be.Executor(f, sleep=lambda s: None)
    first = ex.run(turn("click 1 1", f), f.frame.mapping)
    assert first.release_error and ex.held.empty
    second = ex.run(turn("click 2 2", f), f.frame.mapping)
    assert [r.status for r in second.lines] == ["skipped"] and second.release_error and not second.ok
    assert sum(isinstance(e, ev.MouseDown) for e in f.posted) == 1


def test_n2_a_let_go_cut_short_by_an_interrupt_is_done_again_before_the_next_turn():
    f = fake().raise_in("release_all", KeyboardInterrupt())
    f.state.apply(ev.KeyDown("ctrl"))
    ex = be.Executor(f, sleep=lambda s: None)
    with pytest.raises(KeyboardInterrupt):
        ex.run(turn("click 1 1", f), f.frame.mapping)
    assert f.state.keys == ["ctrl"]
    second = ex.run(turn("click 2 2", f), f.frame.mapping)
    downs = [i for i, e in enumerate(f.posted) if isinstance(e, ev.MouseDown)]
    assert second.ok and f.posted.index(ev.KeyUp("ctrl")) < downs[1] and "ctrl" in second.released


# N3: `released` names only what was really let go; the first let-go of a turn is in its result.
def test_n3_a_failed_fallback_post_lets_go_of_nothing_and_the_next_turn_reports_what_it_let_go():
    f = fake().fail("release_all").fail("post", after=1)
    ex = be.Executor(f, sleep=lambda s: None)
    first = ex.run(turn("hold shift", f), f.frame.mapping)
    assert first.release_error and first.released == [] and ex.held.keys == ["shift"]
    assert "let go of" not in first.text()
    second = ex.run(turn("wait 0", f), f.frame.mapping)
    assert second.ok and second.released == ["shift"] and f.state.empty


def test_a_post_interrupted_part_way_by_raise_after_still_lets_go():
    cmds, f = prepared("click 1 1")
    f.raise_after(2, KeyboardInterrupt())                   # the move and the press go out, then the interrupt
    with pytest.raises(KeyboardInterrupt):
        execute(cmds, f)
    assert f.posted[:2] == [ev.MouseMove(1.5, 1.5), ev.MouseDown()] and f.state.empty
    assert f.released == [["mouse_left"]]


# N4: an unknown-verb refusal never echoes quoted text.
@pytest.mark.parametrize("line", ['"hunter2-Zq9"', '="hunter2-Zq9"', '#3"hunter2-Zq9"', "“hunter2-Zq9”",
                                  "'hunter2-Zq9'", "”hunter2-Zq9”", 'say "hunter2-Zq9"'])
def test_n4_an_unknown_verb_refusal_never_echoes_quoted_text(line):
    t = c.parse(line)
    assert len(t.refused) == 1 and not t.commands
    r = t.refused[0]
    for shown in (r.raw, r.reason, r.text(), *t.reasons(), repr(t), repr(r)):
        assert "hunter2" not in shown, shown
    with pytest.raises(c.Bad) as e:
        c.parse_line(line, c.Context("grid", (0, 0), None))
    assert "hunter2" not in str(e.value)
    assert ("verb before quoted text" in r.reason) if line[0] in "\"'“”" else ("unknown verb" in r.reason)


# N5: the seam checks an action's text and every event's class.
def test_n5_act_takes_text_only_for_type_and_post_takes_only_the_known_event_classes():
    f = fake()
    for action, text in (("press", 5), ("focus", b"x"), ("press", ""), ("type", None), ("type", 5)):
        assert f.act(FIELD, action, text).code == "refused", (action, text)
    assert f.acted == [] and f.act(FIELD, "type", "x").ok and f.act(FIELD, "focus").ok

    @dataclasses.dataclass(frozen=True)
    class Sneaky(ev.KeyDown):
        pass
    for e in (ev.Event(), Sneaky("ctrl")):
        assert be.event_problem(e) and f.post([e]).code == "refused", e
    assert f.posted == []


# N6: ASCII only in a wait.
@pytest.mark.parametrize("line", ["wait 5ſ", "wait 5 s", "wait 5ｓ"])
def test_n6_a_wait_unit_is_ascii(line):
    assert refused(line)


# N7: an app name is never empty or untrimmed, at the parser and again at the seam.
def test_n7_an_app_name_is_not_empty_and_has_no_spaces_around_it():
    f = fake()
    for target in ("", "   ", " Firefox", "Firefox ", "\tFirefox"):
        assert c.app_problem(target), target
        assert f.open(target, "app").code == "refused", target
    assert f.opened == [] and one('open " Firefox "').target == "Firefox" and f.open("Firefox", "app").ok
