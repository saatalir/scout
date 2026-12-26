"""Phase 3 D2 — the vision loop: screenshot → vision role → action → screenshot again to check.

The agent uses vision when the page model cannot describe what is on screen: a chart or map drawn on a canvas,
a plugin, a custom widget, or a whole desktop (D1). The tools act on a `Screen`, which is the browser page by
default (`scout.browser.agent_tools.BrowserScreen`) or the disposable desktop (`scout.desktop.DesktopScreen`).

Every action is located by the vision role from a description ("the Download button under the chart"), never
from raw coordinates the planner guesses, and is followed by a fresh screenshot: if nothing changed, the result
says so, so the planner can try another target instead of assuming success.

Positions (V2 Q9): the vision role answers in the convention of `SCOUT_VISION_COORDS` (`grid`, 0–1000 on both
axes, by default; or `pixels`), and code converts the answer to screenshot pixels (`scout/vision_coords.py`).
Where the screen knows the element at the point and both it and the answer carry a label, the two must agree
(`labels_agree`); otherwise it is a miss and nothing is clicked or typed. The password and CAPTCHA refusals come
first; the cookie and approval gates after, so an approval is never asked for a point that is not the one described.

Gates, enforced here in code for every screen:
- A click whose target, or the element found at the point, looks like it submits or commits something goes
  through the same approval gate as `click_submit` (`approve(Action)`, with every name of the target and the
  enclosing form's names, fields and action URL); denied → nothing is clicked. So does any click, Enter, Space or
  typed line break whose texts speak of paying or of an identity document (`approvals.needs_person`), submit-like
  or not, and any on a payment or identity page (the page's facts, R0) that is not a pure field interaction: those
  always reach the person. Space on a focused submit button, or with a focus the screen cannot name (none, or the
  page itself: its facts still count), is gated like a click; a line break in any form too.
- Typing is refused for passwords: when the target mentions a password/PIN, or the focused element after the
  click is a password field (the browser can tell; a desktop cannot, so the description rule applies there).
- CAPTCHAs and bot checks are never solved: a target that names one is refused, and when the vision role reports
  one on screen the click is not made. The answer is hand_to_human.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import struct
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

from . import budgets, input_guard, models, vision_coords
from .approvals import Action, FormFacts, needs_person, page_action, passive
from .browser.agent_tools import SUBMIT_WORDS, is_field   # one rule for what counts as submitting
from .config import vision_coords_setting

PASSWORD_WORDS = re.compile(r"pass(word|code|phrase)|\bpin\b|κωδικ|passwort|mot de passe|contraseña", re.I)
CAPTCHA_WORDS = re.compile(r"captcha|recaptcha|hcaptcha|turnstile|not a robot|verify (that )?you are (a )?human|"
                           r"bot check|security check|puzzle|select all (the )?(images|squares)", re.I)
COOKIE_WORDS = re.compile(r"cookie|consent|tracking|privacy choices", re.I)
# An affirmative consent ("Consent", "Yes, I consent to all cookies", "Give consent", "Consent & close"), never a
# control about consent ("Manage consent", "Decline consent", "Consent settings", "Informed consent form").
CONSENT_ONLY = re.compile(
    r"^\s*((yes|ok(ay)?),?\s+)?(i\s+)?((give|grant)\s+((my|your)\s+)?)?consent"
    r"(\s+(to\s+)?(all|everything|cookies|tracking|all\s+cookies|all\s+purposes|(all\s+)?cookies\s*(and|&)\s*tracking|"
    r"(all\s+)?(the\s+)?use\s+of\s+cookies))?"
    r"(\s*(and|&)\s*(continue|close|proceed))?\s*[.!]?\s*$", re.I)
# The same affirmatives inside a planner's description ("the blue Consent to all cookies button at the bottom"),
# for when the model gave no label: unambiguous phrases only, never "Manage consent" or "Decline consent".
CONSENT_IN_TEXT = re.compile(
    r"\b((yes|ok(ay)?),?\s+i\s+consent|i\s+consent|(give|grant)\s+((my|your)\s+)?consent|"
    r"consent\s+to\s+(all|everything|cookies|tracking|all\s+purposes)|consent\s*(and|&)\s*(continue|close|proceed))\b"
    r"|[\"'“‘]\s*consent\s*[\"'”’]"           # a quoted "Consent"
    r"|^\s*(the\s+|a\s+)?((?!(decline|reject|refuse|deny|manage|withdraw|revoke|no|not|don|without|change|edit)\b)"
    r"\w+\s+){0,2}consent\s+(button|link|box|option|control)\b", re.I)
ACCEPT_ALL = re.compile(r"\b(accept|allow|agree)\b.{0,12}\b(all|cookies|tracking)\b", re.I)
KEYS = {"enter", "tab", "escape", "backspace", "delete", "space", "pageup", "pagedown", "home", "end",
        "arrowup", "arrowdown", "arrowleft", "arrowright"}

LOOK_SYSTEM = ("You read screenshots for a web research agent. Answer only from what is visible. If a CAPTCHA or "
               "bot check is on screen, say so and do not try to solve it. Never reveal or guess passwords.")


class Screen(Protocol):
    """What the vision loop needs from a screen. All calls are synchronous."""
    name: str

    def shot(self) -> bytes: ...                                  # PNG of what is visible now
    def click(self, x: int, y: int) -> None: ...
    def type_text(self, text: str) -> None: ...
    def key(self, key: str) -> None: ...
    def scroll(self, dy: int) -> None: ...
    def at(self, x: int, y: int) -> dict | None: ...              # the element at a point, if the screen knows
    def focused(self) -> dict | None: ...                         # the focused element, if the screen knows
    def state(self) -> dict: ...                                  # what to report after an action (url, title…)


def png_size(png: bytes) -> tuple[int, int]:
    if png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR":
        raise ValueError("not a PNG screenshot")
    return struct.unpack(">II", png[16:24])


def _strip(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()


# Where a model puts a point when it does not answer {"x": …, "y": …} at the top level (V2 C8): {"point": {"x": …,
# "y": …}}, {"position": [x, y]} …; read as the plain shape by `parse_json`, the one place answers are read.
POINT_KEYS = ("point", "position", "coordinates", "coords", "center", "centre", "location", "click")


def _flat_point(obj: Any) -> Any:
    """A dict whose point is under one of POINT_KEYS (as {"x", "y"} or [x, y]) with its x and y at the top level."""
    if not isinstance(obj, dict) or ("x" in obj and "y" in obj):
        return obj
    for key in POINT_KEYS:
        v = obj.get(key)
        if isinstance(v, dict) and "x" in v and "y" in v:
            return {**obj, "x": v["x"], "y": v["y"]}
        if isinstance(v, (list, tuple)) and len(v) == 2:
            return {**obj, "x": v[0], "y": v[1]}
    return obj


def parse_json(text: str) -> Any:
    """The JSON a model answered: the whole text, a fenced block, or the first object in it (a model may write
    words or a second object around it). A point is read as {"x": …, "y": …} wherever the model put it
    (`POINT_KEYS`)."""
    text = _strip(text)
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return _flat_point(json.loads(text))
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text, m.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return _flat_point(obj)
    return None


def _image_message(png: bytes, prompt: str) -> list[dict]:
    return [{"role": "system", "content": LOOK_SYSTEM},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}},
                {"type": "text", "text": prompt}]}]


def look(llm, png: bytes, question: str, *, max_tokens: int | None = None) -> str:
    """Ask the vision role a question about a screenshot. `max_tokens` is for the eval suite only (it keeps the
    budget its gate was measured with); Scout's own calls take the table's (scout/budgets.py)."""
    budget = max_tokens if max_tokens is not None else budgets.tokens("vision-look", llm)
    r = llm.chat("vision", _image_message(png, question), max_tokens=budget)
    answer = _strip(r.text)
    if not answer:
        raise RuntimeError("the vision model returned an empty answer")
    return answer


def coords_for(llm) -> str:
    """The coordinate convention: the one the model client's settings carry, else `SCOUT_VISION_COORDS`."""
    name = getattr(getattr(llm, "settings", None), "vision_coords", None)
    return vision_coords.convention(name).name if isinstance(name, str) else vision_coords_setting()


def _image_call(llm, build: Callable[[], Any]) -> Any:
    inner = models.real_llm(llm)
    return inner.image_call(build) if inner is not None else build()


def locate(llm, png: bytes, target: str, coords: str | None = None, *, max_tokens: int | None = None) -> dict:
    """Where to click for `target`, asked in convention `coords` (default: `coords_for(llm)`). `max_tokens`: as
    for `look`, the eval suite's only.

    Returns {"x", "y"} in screenshot pixels with the "label" the model read, the convention and the model's own
    numbers ("answer"); or {"missing": reason}; or {"captcha": True}."""
    w, h = png_size(png)

    def request():
        conv = vision_coords.convention(coords or coords_for(llm))
        prompt = (f"Find: {target}\n{conv.ask(w, h)}\n"
                  f'Reply with only a JSON object: {{"x": {conv.number}, "y": {conv.number}, "label": "<the visible text '
                  'of what you chose>"}; or {"missing": "<why>"} if it is not visible; or {"captcha": true} if a CAPTCHA '
                  'or bot check is showing.')
        budget = max_tokens if max_tokens is not None else budgets.tokens("vision-locate", llm)
        r = llm.chat("vision", _image_message(png, prompt), max_tokens=budget)
        return conv, r

    conv, r = _image_call(llm, request)
    got = parse_json(r.text)
    if not isinstance(got, dict):
        return {"missing": f"the vision model gave no usable position ({_strip(r.text)[:120]!r})"}
    if got.get("captcha"):
        return {"captcha": True}
    if "x" not in got or "y" not in got:
        return {"missing": str(got.get("missing") or "not found")[:200]}
    if isinstance(got["x"], bool) or isinstance(got["y"], bool):      # JSON true/false are not positions
        return {"missing": f"bad coordinates {got!r}"[:200]}
    try:
        ax, ay = float(got["x"]), float(got["y"])
    except (TypeError, ValueError):
        return {"missing": f"bad coordinates {got!r}"[:200]}
    if not (math.isfinite(ax) and math.isfinite(ay)):
        return {"missing": f"bad coordinates {got!r}"[:200]}
    if not conv.in_range(ax, ay, w, h):
        return {"missing": f"the position ({ax:g}, {ay:g}) is outside {conv.range_text(w, h)}"}
    x, y = conv.to_pixels(ax, ay, w, h)
    return {"x": x, "y": y, "label": str(got.get("label") or "")[:120], "coords": conv.name, "answer": [ax, ay]}


# Opposite actions: two labels that differ by them never agree ("Reject all" / "Accept all"). Add a word to a group,
# a group, or a phrase pair when a new one turns up.
OPPOSITE_GROUPS: tuple[tuple[frozenset[str], frozenset[str]], ...] = tuple(
    (frozenset(yes.split()), frozenset(no.split())) for yes, no in (
        ("accept allow agree approve consent confirm enable grant",
         "reject decline deny refuse disagree block disable cancel revoke"),
        ("ok confirm place save submit send apply pay buy purchase order book reserve publish post register "
         "transfer continue yes", "cancel discard"),
        ("save keep add create", "delete remove discard"),
        ("next continue forward", "previous prev back"),
        ("show", "hide"), ("open", "close"), ("subscribe", "unsubscribe"), ("follow", "unfollow"),
        ("block", "unblock"), ("buy", "sell"), ("increase", "decrease"), ("first", "last"),
        ("login signin", "logout signout"),
    ))
OPPOSITE_PHRASES: tuple[tuple[str, str], ...] = (
    ("sign in", "sign out"), ("sign in", "sign up"), ("sign up", "sign out"), ("log in", "log out"),
    ("opt in", "opt out"),
    ("turn on", "turn off"), ("switch on", "switch off"), ("zoom in", "zoom out"), ("scroll up", "scroll down"),
)
NEGATIONS = frozenset({"not", "no", "without", "never", "don", "dont"})    # a negation in one label only: opposite
# (an action, its opposite): "Cancel order" is the opposite of "Order", not of "Cancel".
OPPOSITE_PAIRS: tuple[tuple[str, str], ...] = tuple((y, n) for yes, no in OPPOSITE_GROUPS for y in yes for n in no)


def _target_label(target: str) -> str:
    """A planner's description as a label: "the Consent button" → "Consent"."""
    t = re.sub(r"^\s*the\s+", "", target or "", flags=re.I)
    return re.sub(r"\s+(button|link|box|option|control)\s*$", "", t, flags=re.I).strip(" '\"")


def _label_words(text: str) -> list[str]:
    """Lower case; punctuation (a hyphen, a slash) splits words, so "Sign-in" reads as "sign in"."""
    return re.sub(r"[^\w\s]|_", " ", str(text or "").lower()).split()


def _contains(words: list[str], part: list[str]) -> bool:
    n = len(part)
    return any(words[i:i + n] == part for i in range(len(words) - n + 1))


def _opposed(a: list[str], b: list[str]) -> bool:
    """Whether two labels differ by opposite actions: a word pair, a phrase pair, or a negation in one only."""
    sa, sb = set(a), set(b)
    if bool(sa & NEGATIONS) != bool(sb & NEGATIONS):
        return True
    for y, n in OPPOSITE_PAIRS:
        for x, z in ((sa, sb), (sb, sa)):
            if y in x and n not in x and n in z and y not in z:      # "Accept all" / "Reject all"
                return True
            if y in x and n in x and y in z and n not in z:          # "Cancel order" / "Order", "Decline consent" / "Consent"
                return True
    for p, q in OPPOSITE_PHRASES:
        p, q = p.split(), q.split()
        for x, y in ((a, b), (b, a)):
            if _contains(x, p) and _contains(y, q) and not _contains(x, q) and not _contains(y, p):
                return True
    return False


def labels_agree(said: str, seen: str) -> bool:
    """Whether the label the vision role read and the label of the element at the point name the same thing.

    Lower case, punctuation read as a space. They disagree when they differ by opposite actions (`_opposed`:
    OPPOSITE_GROUPS, OPPOSITE_PHRASES, a negation in one only); they agree when they are the same written together ("Sign-in" / "Signin"), when the words of one
    occur in order in the other, or when at least half of the words of the shorter one occur in the longer. A
    label that is empty after this agrees (no check can be made). One function, so a better rule can replace it."""
    a, b = _label_words(said), _label_words(seen)
    if not a or not b:
        return True
    if _opposed(a, b):
        return False
    if "".join(a) == "".join(b) or _contains(a, b) or _contains(b, a):
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    longer = set(long_)
    return sum(1 for word in short if word in longer) * 2 >= len(short)


class VisionTools:
    """The vision tools on whichever screen is current (`screen()`). `approve`: S4's approval gate, given what is
    known of the action; `coords`: the position convention (None: the client's, read at each lookup); `on_denial`:
    told when a gate here refuses (Q8: the agent keeps a hint)."""

    def __init__(self, llm: Any, screen: Callable[[], Screen], approve: Callable[[Action], bool],
                 shots_dir: Path | None = None, actions: list[dict] | None = None, coords: str | None = None,
                 on_denial: Callable[..., None] | None = None) -> None:
        self.llm, self.screen, self.approve = llm, screen, approve
        self.shots_dir, self.actions, self.on_denial = shots_dir, actions, on_denial
        self._coords = vision_coords.convention(coords).name if coords is not None else None

    @property
    def coords(self) -> str:
        """The convention a lookup asks in: the one given, else the client's now (`coords_for`: after a model switch
        the new model's, V2 N10), never the one read when the tools were made."""
        return self._coords or vision_coords.convention(coords_for(self.llm)).name

    @coords.setter
    def coords(self, value: str | None) -> None:
        self._coords = vision_coords.convention(value).name if value is not None else None

    def _denied(self, gate: str, refused: str, scr: "Screen | None" = None) -> None:
        """Q8: a gate here refused: the agent keeps a denial hint (never the text that was to be typed)."""
        if self.on_denial is None:
            return
        try:
            url = scr.state().get("url") if scr is not None else None
        except Exception:  # noqa: BLE001
            url = None
        try:
            self.on_denial(gate, refused, url=url)
        except Exception:  # noqa: BLE001 - a hint never breaks a tool
            pass

    def _save(self, png: bytes) -> str | None:
        if self.shots_dir is None:
            return None
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        path = self.shots_dir / f"vision-{len(list(self.shots_dir.glob('vision-*.png'))) + 1}.png"
        path.write_bytes(png)
        return str(path)

    def _after(self, scr: Screen, before: bytes) -> dict:
        after = scr.shot()
        changed = hashlib.sha256(after).digest() != hashlib.sha256(before).digest()
        out: dict[str, Any] = {"screen": scr.name, "changed": changed, **scr.state()}
        if not changed:
            out["note"] = ("The screen did not change after this action: it may have missed. Check with vision_look, "
                           "or describe the target differently.")
        out["screenshot"] = self._save(after)
        return out

    def look(self, a: dict) -> dict:
        scr = self.screen()
        png = scr.shot()
        question = str(a.get("question") or "Describe what is on the screen.")
        answer = look(self.llm, png, question)
        return {"screen": scr.name, "answer": answer, "screenshot": self._save(png), **scr.state()}

    def click(self, a: dict) -> dict:
        target = str(a.get("target") or "").strip()
        if not target:
            return {"error": "describe the target to click (its visible text and where it is)"}
        if CAPTCHA_WORDS.search(target):
            self._denied("captcha", f'click "{target}"')
            return {"error": "Scout never solves CAPTCHAs or bot checks: use hand_to_human."}
        scr = self.screen()
        before = scr.shot()
        where = locate(self.llm, before, target, self._coords)
        if where.get("captcha"):
            self._denied("captcha", f'click "{target}" (a CAPTCHA was on screen)', scr)
            return {"error": "a CAPTCHA or bot check is on screen: Scout never solves it. Use hand_to_human.",
                    "screenshot": self._save(before)}
        if "missing" in where:
            return {"error": f"could not find {target!r} on screen: {where['missing']}. Scroll, or look first.",
                    "screenshot": self._save(before)}
        x, y, label = where["x"], where["y"], where["label"]
        el = scr.at(x, y) or {}
        # The hard limits first: they refuse whatever the point is. Then the element check (Q9), so the cookie and
        # approval gates below only ever judge the point that is clicked.
        seen = self._names(el)                        # every name of the element at the point; each gate reads all
        if el.get("password"):
            self._denied("password", f'click "{target}" (a password field)', scr)
            return {"error": "that is a password field: Scout never types passwords here. For a site in the vault use sign_in; otherwise hand_to_human."}
        if el.get("captcha") or any(CAPTCHA_WORDS.search(n) for n in [label, *seen]):
            self._denied("captcha", f'click "{target}"', scr)
            return {"error": "that is a CAPTCHA or bot check: Scout never solves it. Use hand_to_human."}
        miss = self._label_miss(label, el, x, y, "clicked")
        if miss:
            return {**miss, "screenshot": self._save(before)}
        names = " ".join(filter(None, [target, label, *seen]))
        if self._cookie_accept(target, label, seen):
            self._denied("cookie", f'click "{label or target}" (accepts cookies or tracking)', scr)
            return {"error": "Scout never accepts cookies or tracking for the user: decline non-essential cookies "
                             "(\"Reject all\", \"Necessary only\"), or get the content another way."}
        decision = None
        shown = label or target
        summary = str(a.get("action_summary") or f'Click "{shown}" on {scr.state().get("url", scr.name)}')
        summary += self._reads(shown, seen)
        action = self._action(scr, summary, target, label, *seen, el=el)
        # A submit, or (S4) anything that speaks of paying or of an identity document, submit-like or not, or (R0)
        # anything on a payment or identity page but a pure field interaction. A field the screen names as one (a
        # checkbox, a text box) that carries no script of its own (R9) commits nothing: its own names count, not
        # its form's or its page's.
        if el.get("submit_like") or SUBMIT_WORDS.search(names) or needs_person(
                passive(action) if self._passive(el) else action):
            if not self.approve(action):
                return {"decision": "denied", "note": "The human did not approve; nothing was clicked."}
            decision = "approved"
        input_guard.check()
        scr.click(x, y)
        out = {"clicked": {"x": x, "y": y, "label": label, **({"element": el.get("label")} if el else {})},
               **self._after(scr, before)}
        if decision:
            out["decision"] = decision
        self._record("vision_click", {"target": target}, label)
        return out

    @staticmethod
    def _accepts_cookies(target: str, label: str, context: str = "") -> bool:
        """Whether clicking `label` accepts cookies or tracking; `context` is the element's other names (an
        aria-label "Cookie notice" on a button that reads "Continue")."""
        from .browser.consent import is_reject_label
        if is_reject_label(label) or (not label and is_reject_label(target)):
            return False
        if ACCEPT_ALL.search(label or target) or CONSENT_ONLY.match(label or _target_label(target)) or (
                not label and CONSENT_IN_TEXT.search(target)):
            return True
        return bool(COOKIE_WORDS.search(" ".join((target, label, context)))
                    and re.search(r"\b(accept|allow|agree|ok(ay)?|got it|continue)\b", label or target, re.I))

    def _cookie_accept(self, target: str, label: str, seen: list[str]) -> bool:
        """The cookie gate over every name: the model's label and each name of the element, in the element's context."""
        return cookie_accept(target, label, seen)

    @staticmethod
    def _blank(el: dict | None) -> bool:
        """S1: the screen found no element (the point or the focus is on the page itself, body or html). Not a known
        element, but its page facts count."""
        return isinstance(el, dict) and el.get("tag") in ("body", "html")

    @staticmethod
    def _passive(el: dict | None) -> bool:
        """A pure field interaction: the screen says the element is a field (editable, or a checkbox, a radio, a
        dropdown), not a submit, and that it carries no script of its own (R9). A screen that cannot tell: no."""
        el = el or {}
        return ((el.get("editable") is True or is_field(el.get("tag"), el.get("type")))
                and not el.get("submit_like") and el.get("scripted") is False)

    @staticmethod
    def _action(scr: "Screen", summary: str, *names: str, el: dict | None = None) -> Action:
        """S4: what the approval gate is told: the summary, the screen's page (if it has one), every name the
        target was given (the planner's description, the vision role's label, the element's own names), where the
        screen knows them the enclosing form's names, fields and action URL (so a card-number form is a payment, and
        SCOUT_AUTO_APPROVE_DOMAINS judges where it submits: R6), and whether the page is a payment or identity page
        (R0). Vision is never told the form's method, input types or scripts, so nothing it does counts as changing
        nothing."""
        try:
            url = scr.state().get("url")
        except Exception:  # noqa: BLE001
            url = None
        form = None
        el = el or {}
        if el.get("has_form") or el.get("form_names") or el.get("form_fields"):
            action_url = el.get("action_url")
            form = FormFacts(method=None, scripted=None, input_types=None,
                             names=tuple(str(n) for n in el.get("form_names") or () if n),
                             fields=tuple(str(n) for n in el.get("form_fields") or () if n),
                             action_url=str(action_url) if action_url else None)
        action = Action(summary=summary, url=url, names=tuple(dict.fromkeys(n for n in names if n)), form=form)
        return page_action(action, el.get("page"))

    @staticmethod
    def _reads(shown: str, seen: list[str]) -> str:
        """For an approval: the element's names that differ from what the model called it, so the person sees what
        is really there."""
        other = [n for n in seen if n.lower() != shown.lower()]
        return f' (the element there reads "{"; ".join(other)}")' if other else ""

    @staticmethod
    def _names(el: dict) -> list[str]:
        """Every name the screen gives the element at a point (the browser: aria, label, text, title, alt)."""
        return [str(n).strip() for n in (el.get("labels") or [el.get("label")]) if str(n or "").strip()]

    @staticmethod
    def _label_miss(label: str, el: dict, x: int, y: int, verb: str) -> dict | None:
        """Q9: the label the vision role read against the names of the element the screen finds at the point (any one
        of them may agree); None = no miss. Called after the password and CAPTCHA refusals, so it never sees such
        an element; it would not name one."""
        names = VisionTools._names(el)
        if el.get("password") or not label.strip() or not names or any(labels_agree(label, n) for n in names):
            return None
        error = (f"the vision model chose {label!r}, but the element at pixel ({x}, {y}) is {names[0]!r}: nothing was "
                 f"{verb}. Describe the target differently, or look first.")
        return {"error": error, "mismatch": {"label": label, "element": names[0], "x": x, "y": y}}

    def _password_on_screen(self, png: bytes, x: int, y: int) -> bool:
        """A screen that cannot see inside the page (the desktop): ask the vision role about the field, naming the
        point in the convention the model answers in."""
        def request():
            conv = vision_coords.convention(self.coords)
            w, h = png_size(png)
            where = conv.phrase(*conv.from_pixels(x, y, w, h))
            return look(self.llm, png, f"Is the input field {where} a password, PIN or secret-code field "
                                         "(masked characters, or labelled password, PIN or passcode)? Reply yes or no.")

        answer = _image_call(self.llm, request)
        return answer.strip().lower().startswith("yes")

    def type(self, a: dict) -> dict:
        target, text = str(a.get("target") or "").strip(), str(a.get("text") or "")
        if PASSWORD_WORDS.search(target):
            self._denied("password", f'type into "{target}"')
            return {"error": "Scout never types passwords or PINs here: for a site in the vault use sign_in; otherwise hand_to_human so the person signs in."}
        if CAPTCHA_WORDS.search(target):
            self._denied("captcha", f'type into "{target}"')
            return {"error": "Scout never solves CAPTCHAs or bot checks: use hand_to_human."}
        scr = self.screen()
        before = scr.shot()
        if target:
            where = locate(self.llm, before, target, self._coords)
            if where.get("captcha"):
                self._denied("captcha", f'type into "{target}" (a CAPTCHA was on screen)', scr)
                return {"error": "a CAPTCHA or bot check is on screen: Scout never solves it. Use hand_to_human."}
            if "missing" in where:
                return {"error": f"could not find {target!r} on screen: {where['missing']}"}
            el = scr.at(where["x"], where["y"])
            page_only = None
            if self._blank(el):         # no element at the point: as unknown as before, but the page's facts count
                page_only, el = {"page": el.get("page")}, None
            seen = self._names(el or {})
            said = [n for n in (where.get("label", ""), *seen) if n]
            if (el or {}).get("captcha") or any(CAPTCHA_WORDS.search(n) for n in said):
                self._denied("captcha", f'type into "{target}"', scr)
                return {"error": "that is a CAPTCHA or bot check: Scout never solves it. Use hand_to_human."}
            if (el or {}).get("password") or any(PASSWORD_WORDS.search(n) for n in said) or (
                    el is None and self._password_on_screen(before, where["x"], where["y"])):
                self._denied("password", f'type into "{target}" (a password field)', scr)
                return {"error": "that is a password field: Scout never types passwords here. For a site in the vault use sign_in; otherwise hand_to_human."}
            miss = self._label_miss(where.get("label", ""), el or {}, where["x"], where["y"], "typed")
            if miss:
                return miss
            # Typing first clicks the point, so a button there (a submit, a cookie accept) must not be pressed ungated.
            # The browser says whether the point is a field; a screen that cannot tell (the desktop) is judged by
            # the words: a cookie accept is refused, a submit is approved first, as by vision_click.
            label = where.get("label", "")
            field = el is not None and el.get("editable") is True        # the browser says: a field
            if not field and self._cookie_accept(target, label, seen):
                self._denied("cookie", f'type into "{label or target}" (it accepts cookies or tracking)', scr)
                return {"error": "the point is a button or a link, not a field: nothing was clicked or typed. Describe "
                                 "the field, or use vision_click for the button."}
            if (el or {}).get("submit_like") or (el is not None and el.get("editable") is False):
                return {"error": "the point is a button or a link, not a field: nothing was clicked or typed. Describe "
                                 "the field, or use vision_click for the button."}
            if el is not None and el.get("editable") is not True and SUBMIT_WORDS.search(" ".join(seen)):
                return {"error": "the point is a button or a link, not a field: nothing was clicked or typed. Describe "
                                 "the field, or use vision_click for the button."}
            if el is None or el.get("editable") is not True:
                summary = (f'Click "{label or target}" to type into it on {scr.state().get("url", scr.name)}'
                           + self._reads(label or target, seen))
                action = self._action(scr, summary, target, label, *seen, el=el or page_only)
                if SUBMIT_WORDS.search(" ".join(said + [target])) or needs_person(action):
                    if not self.approve(action):
                        return {"decision": "denied", "note": "The human did not approve; nothing was clicked or typed."}
            input_guard.check()
            scr.click(where["x"], where["y"])
        focus = scr.focused()
        blank = self._blank(focus)      # the focus is on the page itself: no field has it
        if (focus is None or blank) and not target:
            return {"error": "on this screen Scout cannot tell which field has focus: describe the field (target)."}
        focus = {"page": focus.get("page")} if blank else (focus or {})
        names = self._names(focus)
        if focus.get("password") or any(PASSWORD_WORDS.search(n) for n in names):
            self._denied("password", f'type into "{target or "the focused field"}" (a password field)', scr)
            return {"error": "the focused field is a password field: nothing was typed. For a site in the vault use sign_in; otherwise hand_to_human."}
        if focus.get("captcha") or any(CAPTCHA_WORDS.search(n) for n in names):
            self._denied("captcha", "type into the focused field (a CAPTCHA)", scr)
            return {"error": "the focused field belongs to a CAPTCHA or bot check: Scout never solves it. Use "
                             "hand_to_human."}
        # Typed keys reach whatever has focus: a space or a line break on a focused button presses it.
        # What the screen does not say is not assumed: a focused element is a field only when it says so.
        if focus.get("editable") is False or focus.get("submit_like") or (focus.get("editable") is not True and (
                self._cookie_accept("", "", names) or SUBMIT_WORDS.search(" ".join(names)))):
            return {"error": "the focused element is a button or a link, not a field: nothing was typed. Describe "
                             "the field (target), or use vision_click for the button."}
        if "\n" in text or "\r" in text:          # a line break can submit a form, as Enter does
            where = f' into "{names[0]}"{self._reads(names[0], names)}' if names else ""
            summary = (f"Type text with a line break{where} (it may submit the form) on "
                       f"{scr.state().get('url', scr.name)}")
            action = self._action(scr, summary, target, *names, el=focus)
            # Not known to be outside a form, inside any form (R5), or a payment or identity action or page: asked.
            if (focus.get("in_form") is not False or focus.get("submit_like") or focus.get("has_form")
                    or needs_person(action)):
                if not self.approve(action):
                    return {"decision": "denied", "note": "The human did not approve; nothing was typed."}
        input_guard.check()
        scr.type_text(text)
        self._record("vision_type", {"target": target, "text": text}, target)
        return {"typed": len(text), **self._after(scr, before)}

    def key(self, a: dict) -> dict:
        k = str(a.get("key") or "").strip().lower().replace(" ", "")
        if k not in KEYS:
            return {"error": f"unknown key {a.get('key')!r}; use one of {sorted(KEYS)}"}
        scr = self.screen()
        before = scr.shot()
        if k in ("enter", "space"):     # Enter can submit a form, Space presses a focused button: gated as a click
            el = scr.focused()
            unknown = el is None or self._blank(el)     # S1: the focus on the page itself is no known element
            if k == "enter" and (el or {}).get("password"):
                self._denied("password", "press Enter in a password field", scr)
                return {"error": "the focused field is a password field: Scout does not sign in here. For a site in the "
                                 "vault use sign_in; otherwise hand_to_human."}
            where = scr.state().get("url", scr.name)
            names = self._names(el or {})
            summary = str(a.get("action_summary") or (
                f"Press Enter to submit the form on {where}" if k == "enter" else
                f'Press Space on "{names[0] if names else "the focused element"}" on {where}'))
            action = self._action(scr, summary, *names, el=el)
            if k == "enter":            # a screen that cannot tell (el None): ask; inside any form: ask
                gated = unknown or bool(el.get("in_form") or el.get("has_form") or el.get("submit_like"))
                judged = action
            else:                       # Space presses a focused button; a screen that cannot tell (el None): ask.
                gated = unknown or bool(el.get("submit_like"))          # R5
                # Space on a field with no script of its own (a checkbox) commits nothing: its own names count
                judged = passive(action) if self._passive(el) else action
            if gated or needs_person(judged):
                if not self.approve(action):
                    return {"decision": "denied", "note": f"The human did not approve; {k.capitalize()} was not "
                                                          "pressed."}
        input_guard.check()
        scr.key(k)
        self._record("vision_key", {"key": k}, None)
        return self._after(scr, before)

    def scroll(self, a: dict) -> dict:
        scr = self.screen()
        before = scr.shot()
        input_guard.check()
        scr.scroll(-700 if a.get("direction") == "up" else 700)
        return self._after(scr, before)

    def _record(self, tool: str, args: dict, label: str | None) -> None:
        if self.actions is not None:
            self.actions.append({"tool": tool, "args": args, "label": label, "kind": "vision"})

    def call(self, name: str, a: dict) -> dict:
        fn = {"vision_look": self.look, "vision_click": self.click, "vision_type": self.type,
              "vision_key": self.key, "vision_scroll": self.scroll}[name]
        try:
            return fn(a)
        except input_guard.Stopped as e:
            return {"error": str(e)}


def cookie_accept(target: str, label: str, seen: list[str], around: Sequence[str] = ()) -> bool:
    """The cookie rule, one place for every screen (the vision tools, and the desktop gate of V2 C3): whether
    pressing what is described (`target`), read (`label`) or named (`seen`: every name of the element) accepts
    cookies or tracking. Each name is judged in the context of the others and of `around` (the window or dialog it
    is in: an "OK" in a window titled "Cookie notice" accepts); `around` is never judged as a label itself."""
    context = " ".join([*seen, *around])
    return any(VisionTools._accepts_cookies(target, n, context) for n in (label or (seen[0] if seen else ""), *seen))


def _tool(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": list(properties) if required is None else required}}}


VISION_TOOLS = [
    _tool("vision_look", "Look at the screen (the browser page, or the desktop when one is open) and answer a "
          "question about it: read a chart or map drawn on a canvas, a picture, a custom widget. Use when the page's "
          "element list and text do not show what you need.", {"question": {"type": "string"}}),
    _tool("vision_click", "Click something you describe by what it looks like and where it is (\"the blue Download "
          "button under the chart\"); Scout finds it on a screenshot. For things the element list does not show. "
          "Clicks that submit or commit something ask the human first.",
          {"target": {"type": "string"},
           "action_summary": {"type": "string", "description": "If it submits or commits: what will happen."}},
          ["target"]),
    _tool("vision_type", "Click a field you describe, then type text into it. Never passwords.",
          {"target": {"type": "string"}, "text": {"type": "string"}}),
    _tool("vision_key", "Press one key on the screen: enter, tab, escape, backspace, delete, space, pageup, "
          "pagedown, home, end, arrowup/down/left/right. Enter in a form asks the human first.",
          {"key": {"type": "string"}, "action_summary": {"type": "string"}}, ["key"]),
    _tool("vision_scroll", "Scroll the screen.", {"direction": {"type": "string", "enum": ["down", "up"]}}, []),
]
VISION_TOOL_NAMES = {t["function"]["name"] for t in VISION_TOOLS}
