"""V2 C1 (command lines) and C2 (planned events and the backend seam), ported from Freefall's design.

C1: every verb parses into its typed command, every limit holds at its edge, every rejection names the line and what
was expected, and a turn with a malformed line runs nothing. Offline; nothing here posts an OS event."""

from __future__ import annotations

import pytest

from scout import vision_coords
from scout.computer import commands as c
from scout.computer import keys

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
    ("type 'it''", None, None),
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
    ('open "Firefox"', c.Open, lambda x: x.target == "Firefox" and not x.url),
    ('open "Downloads"', c.Open, lambda x: x.target == "Downloads"),
    ('open "https://example.org/a?b=1"', c.Open, lambda x: x.url),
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
    if kind is None:
        return
    cmd = one(line)
    assert type(cmd) is kind
    assert check(cmd)
    assert cmd.line == 1 and cmd.raw == c.clean(line)
    again = one(cmd.text())                 # the canonical line parses to the same command
    assert again == cmd or type(cmd) in (c.ElementPress, c.ElementFocus, c.ElementType)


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


def test_open_takes_an_app_a_folder_or_an_http_link_only():
    for target in ("Firefox", "Text Editor", "~/Downloads", "/home/u/Documents", "https://example.org",
                   "http://localhost:8080/x"):
        assert one(f'open "{target}"').target == target
    for target in ("file:///etc/passwd", "javascript:alert(1)", "ssh://host", "mailto:a@b.c", "data:text/html,x",
                   "https://user@example.org", "https:///nohost", "https://exa mple.org", "http://a\\b.org"):
        assert "expected: open" in refused(f'open "{target}"'), target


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
