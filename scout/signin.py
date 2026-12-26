"""V2 S3: `sign_in`. Scout's own code signs in to a site in the vault; the model never sees a credential.

    sign_in(site?)     the vault entry by its name, else the one whose domain the browser's page is on

The threat model. The vault entry's own site is trusted with the credentials it was given: a script on it can read
a filled field, and Scout does not try to stop that. Scout defends against (1) typing or sending the credentials to
any other site, (2) a secret reaching anything Scout records or shows to the model, (3) a false outcome (reporting
signed in when not, or failed when signed in). The guard is strict while a sign-in runs and light afterwards, so
ordinary research after a sign-in is not slowed or blocked.

What happens, in code, in this order:

1. The entry: `vault.Vault().get(site)`, or `entry_for_url(page URL)` (the most specific domain).
2. The domain check (`url_problem`): the page's real URL (after redirects) must be on one of the entry's domains or a
   subdomain of one, by scout/sitematch.py's rule (never a registrable-domain guess); over https, or plain http only
   on a loopback host (`PLAIN_HTTP_OK`: a loopback address, `localhost`, a name under `.localhost`). Every step checks
   it again, and also every frame whose fields are used and the URL the form submits to. Refused: the Q8 gate
   `sign-in-domain`; nothing is typed. And again at the moment of use (`SignIn._checked`): immediately before every
   fill and every submit, the page, the frame, the element's own document and the live form target (`LIVE_JS`); the
   element by its handle, bound to its document. A password or code goes only into a form whose method is an
   explicit post (or no form: a script sends it), and never into a form with a submitter (visible or not) that
   submits elsewhere or by another method, or that opens its answer in another tab or window (a target other than
   empty or `_self`, on the form, a submitter or `<base>`). A form is submitted by its button, or by
   requestSubmit() with no submitter (its own method and action), never by Enter (fields outside any form only).
   The request guard (`RequestGuard`) stays on the browser for the rest of the task, on every context, and on
   Scout's own pages and those opened from them (never the user's tabs): any request carrying the password, a code
   or the seed, in any encoding, in its URL, body or headers, to a host off the entry's domains is aborted, each
   redirect hop too (CDP), and so is a WebSocket whose URL carries one. Strict during a sign-in: a body it cannot
   read counts as carrying one. Light after it: such a body goes.
3. The site profile (the agent, `Scout._sign_in_profile`): the browser moves to the entry's site profile so the
   sign-in persists; none for the site: one is made from the profile of the task's route. Never across the Tor choice.
4. The fields (FIELD_RULES, one ordered table), the submit control (SUBMIT_RULES), steps (user name, then Next, then
   password; a one-time-code step) up to STEP_LIMIT. A CAPTCHA or bot check ends in a hand-off. A one-time code comes
   from the entry's seed (`vault.otp_now`), typed only into a single code field in a challenge form; no seed, or
   the code asked in several boxes: a hand-off ("enter the code sent to you").
5. Each submit goes through the approval gate as an `Action(kind="sign-in")`: the payment and identity classes come
   first (a sign-in on a payment page still asks the person); an ordinary sign-in needs no approval in any mode.
6. The outcome (OUTCOME_RULES), judged conservatively: a code field left on the page (`code_fields`) is never a
   success; an informational box is no error. Signed in, or a failure with its reason. A failure ends: a second
   `sign_in` for the same site in the task is refused (ATTEMPT_LIMIT) and the failure is a Q8 hint
   (`sign-in-failed`); every field it filled that is still on the page is emptied first.

Limits that remain (docs/SETUP.md §4.6): what is sent over an open WebSocket is not read, and a socket a worker
opens is not seen; a tab opened with no link to Scout's pages gets only the context route (no redirect hops); after
a sign-in an unreadable body goes.

The secret never leaves the vault and the page. Values are filled by Playwright's `fill` on the located element:
through no agent tool, into no log. The page JS here reads attributes and label texts, never a field's value. A
filled field is marked `data-scout-secret`, so a page snapshot never reads it, and every screenshot masks it (with
every password and one-time-code field: `agent_tools.secret_masks`). Errors carry a fixed text, never an exception's.
Before anything is typed, the user name, the password and the seed (and each code when it is computed) go to the
task's scrubber (scout/redact.py): whatever the site echoes back is replaced wherever text is recorded or shown to
the model. The model gets `{signed_in: true}` or `{signed_in: false, reason, next}`; the record keeps the site, the
outcome and the reason. Anything that ends a sign-in after a submit is a failed attempt (it counts toward
ATTEMPT_LIMIT).
"""

from __future__ import annotations

import asyncio
import base64
import html
import ipaddress
import re
import secrets
import threading
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import unquote, unquote_plus, urlsplit

from . import input_guard, sitematch
from .approvals import CARD_FIELD, Action, normalise, page_action

ATTEMPT_LIMIT = 1          # sign-in attempts per site and task that may fail; the next one is refused
STEP_LIMIT = 4             # submits in one sign-in (user name, password, one-time code, and one more)
SETTLE_SECONDS = 0.6       # after a submit, once the page has loaded: script-driven changes
LOAD_TIMEOUT_MS = 15000
FILL_TIMEOUT_MS = 10000

SIGN_IN_TOOL = {"type": "function", "function": {
    "name": "sign_in",
    "description": "Sign in to a site that is in Scout's vault, on the sign-in page open in the browser. Scout's own "
                   "code checks the domain, fills the fields and submits; you never see or type the credentials. "
                   "Returns signed_in true, or false with the reason and what to do next. For a site not in the "
                   "vault, hand the sign-in to a person (hand_to_human).",
    "parameters": {"type": "object", "properties": {
        "site": {"type": "string", "description": "The vault entry's name; leave out to use the entry for the "
                                                  "page's own domain."}},
        "required": []}}}


# -- the domain check ---------------------------------------------------------------------------------------------

def plain_http_ok(host: str) -> bool:
    """Plain http is accepted only for a loopback host: nothing leaves the machine the browser runs on."""
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return host == "localhost" or host.endswith(".localhost")      # RFC 6761 §6.3: always loopback


PLAIN_HTTP_OK: Callable[[str], bool] = plain_http_ok


def url_problem(url: str | None, domains: tuple[str, ...] | list[str]) -> str | None:
    """None when credentials for `domains` may go to `url`; else why not. The rule is sitematch's: http(s), no user
    name or backslash in the authority, the host is a stored domain or a subdomain of one. Plain http only on a
    loopback host."""
    host = sitematch.host_of(url or "")
    if host is None:
        return "the address is not an http(s) page Scout can check"
    if not any(sitematch.host_matches(host, d) for d in domains):
        return f"{host} is not one of the vault entry's domains ({', '.join(domains)}) or a subdomain of one"
    if urlsplit(str(url)).scheme.lower() != "https" and not PLAIN_HTTP_OK(host):
        return f"{host} is served over plain http; Scout sends credentials over https only"
    return None


# -- what a survey of the page finds -------------------------------------------------------------------------------

@dataclass
class Field:
    """An input the page shows, by its attributes and labels (never its value)."""
    k: str                      # data-scout-cand on the element
    type: str
    autocomplete: str
    names: tuple[str, ...]
    form: tuple[int, int]       # (frame index, form index; -1: no form)
    frame: Any = None           # the Playwright Frame
    required: bool = False      # S5: the required attribute or aria-required=true

    @property
    def text(self) -> str:
        return normalise(" ".join(self.names))


@dataclass
class Box:
    """S5: a checkbox, radio button, select or file input (never its value or whether it is checked)."""
    k: str
    kind: str                   # checkbox | radio | select | file
    names: tuple[str, ...]
    form: tuple[int, int]
    required: bool = False
    frame: Any = None

    @property
    def text(self) -> str:
        return normalise(" ".join(self.names))


@dataclass
class Button:
    k: str
    names: tuple[str, ...]
    submitter: bool
    form: tuple[int, int]
    action: str | None          # the URL it submits to (formaction, else the form's action); None: the page's own
    frame: Any = None

    @property
    def text(self) -> str:
        return normalise(" ".join(self.names))


@dataclass
class Survey:
    url: str = ""
    problem: str | None = None              # the domain check failed (page, frame or form target)
    captcha: bool = False
    fields: list[Field] = field(default_factory=list)
    buttons: list[Button] = field(default_factory=list)
    boxes: list[Box] = field(default_factory=list)          # S5: checkboxes, radios, selects, file inputs
    form_actions: dict[tuple[int, int], str | None] = field(default_factory=dict)
    foreign_password: bool = False           # a password field in a frame that failed the domain check
    text: str = ""
    alerts: str = ""                         # the text of alert regions (role=alert, aria-live=assertive)
    class_alerts: str = ""                   # ... of elements whose class or id says error, alert or invalid

    def passwords(self) -> list[Field]:
        return [f for f in self.fields if f.type == "password"]


# -- the field-finding rules ---------------------------------------------------------------------------------------
# Each rule: a role, what it recognises, and a test of one Field. For a role, the first rule that matches any field
# decides; later rules are tried only when no field matched the earlier ones. Words are read over normalised names
# (labels, name, id, placeholder, aria-label, title): camelCase split, `_ - / .` as spaces, accents folded.

TEXT_TYPES = ("text", "email", "tel", "number", "")
USER_WORDS = re.compile(r"(?<!\w)(user\w*|e ?mail\w*|login|log in|sign in|account\w*|benutzer\w*|identifiant|"
                        r"usuario|utente|χρηστ\w*)(?!\w)")
# One-time-code wording only: never a bare "code", "token", "verification" or "authenticat*" (a postal code, a promo
# code, an API token). Read over normalised names (lower case, `_ - / .` as spaces, camelCase split).
OTP_WORDS = re.compile(r"(?<!\w)(otp|totp|2fa|mfa|one ?time( pass ?code| code| password| pin)?|passcode|"
                       r"verification code|security code|authentication code|authenticator( app)? code|"
                       r"(log ?in|sign ?in) code|2 ?step|two ?step|sms code|(6|six) ?digit code|"
                       r"two ?factor( authentication)?( code)?|auth code|google authenticator|"
                       r"bestatigungscode|einmalcode|codigo de verificacion|code de verification|"
                       r"κωδικος επαληθευσης)(?!\w)")


def _tokens(f: Field) -> set[str]:
    return set(f.autocomplete.split())


def challenge_form(f: Field, fields: list[Field]) -> bool:
    """A one-time code goes only into a challenge form: the code field is the only text-like input of its form (or,
    outside any form, of its frame); hidden inputs, checkboxes ("remember this device") and type=search inputs are
    not counted (never surveyed, or no part of a challenge), nor inputs of other forms. A card form's "security
    code" beside a card number, or a code field beside other inputs, is no challenge."""
    return all(g.k == f.k or g.type == "search" for g in fields if g.form == f.form)


def card_code(f: Field, fields: list[Field]) -> bool:
    """A card's security code, not a one-time code: the field itself is a cc-* field, or another field of its form
    is a card field (a cc-* autocomplete, or card wording: approvals.CARD_FIELD)."""
    if any(t.startswith("cc-") for t in _tokens(f)):
        return True
    return any(g.k != f.k and g.form == f.form and (any(t.startswith("cc-") for t in _tokens(g))
                                                    or bool(CARD_FIELD.search(g.text))) for g in fields)


def code_fields(fields: list[Field], *, after_secret: bool = True) -> list[Field]:
    """Every one-time-code field on the page, in a challenge form or not: autocomplete=one-time-code, or (once a
    password or code was sent) OTP wording, but a card's security code. Used to judge (a sign-in with one of these
    left on the page is never a success) and to find split code boxes; a code is typed only by FIELD_RULES."""
    out = []
    for f in fields:
        if f.type == "password":
            continue
        if "one-time-code" in _tokens(f) or (after_secret and f.type in TEXT_TYPES and bool(OTP_WORDS.search(f.text))
                                             and not card_code(f, fields)):
            out.append(f)
    return out


@dataclass(frozen=True)
class FieldRule:
    role: str                           # username | password | otp
    recognises: str
    test: Callable[[Field], bool]
    after_secret_only: bool = False     # only once a password or code was submitted in this sign-in
    challenge: bool = False             # only the sole text-like input of its form (challenge_form)


FIELD_RULES: tuple[FieldRule, ...] = (
    FieldRule("password", "type=password (not a new password)",
              lambda f: f.type == "password" and "new-password" not in _tokens(f)),
    FieldRule("otp", "autocomplete=one-time-code, alone in its form",
              lambda f: "one-time-code" in _tokens(f) and f.type != "password", challenge=True),
    FieldRule("otp", "one-time-code wording (otp, 2fa, passcode, verification code...), alone in its form",
              lambda f: f.type in TEXT_TYPES and bool(OTP_WORDS.search(f.text)), after_secret_only=True,
              challenge=True),
    FieldRule("username", "autocomplete=username or email",
              lambda f: f.type in TEXT_TYPES and bool(_tokens(f) & {"username", "email"})),
    FieldRule("username", "type=email", lambda f: f.type == "email"),
    FieldRule("username", "names such as user, email, login, account",
              lambda f: f.type in TEXT_TYPES and bool(USER_WORDS.search(f.text))),
)


def fields_for(role: str, fields: list[Field], *, after_secret: bool, taken: set[str] = frozenset()) -> list[Field]:
    """The fields of one role by FIELD_RULES: those of the first rule (in table order) that matches any."""
    for rule in FIELD_RULES:
        if rule.role != role or (rule.after_secret_only and not after_secret):
            continue
        hit = [f for f in fields if f.k not in taken and rule.test(f)
               and (not rule.challenge or challenge_form(f, fields))]
        if hit:
            return hit
    return []


@dataclass
class Picked:
    username: Field | None = None
    password: Field | None = None
    otp: Field | None = None
    problem: str | None = None
    split_code: bool = False            # the code is asked in several boxes of one form: a person enters it


def pick(fields: list[Field], *, after_secret: bool) -> Picked:
    """The sign-in fields of a page. A form with two password fields, or only a new-password field, is not a
    sign-in form (sign-up or a password change): refused. Several password forms and no way to tell: refused."""
    if any(f.type == "password" and "new-password" in _tokens(f) for f in fields) and not any(
            f.type == "password" and "new-password" not in _tokens(f) for f in fields):
        return Picked(problem="the page asks for a new password (a sign-up or a password change), not a sign-in")
    pws = fields_for("password", fields, after_secret=after_secret)
    users = fields_for("username", fields, after_secret=after_secret, taken={f.k for f in pws})
    out = Picked()
    if pws:
        every: dict[tuple[int, int], int] = {}            # every password input per form, new passwords too
        for f in fields:
            if f.type == "password":
                every[f.form] = every.get(f.form, 0) + 1
        if any(every[f.form] > 1 for f in pws):          # in one form, or outside forms in one frame
            return Picked(problem="a form has several password fields (a sign-up or a password change), not a sign-in")
        if len(pws) == 1:
            out.password = pws[0]
        else:
            with_user = [f for f in pws if any(u.form == f.form for u in users)]
            if len(with_user) != 1:
                return Picked(problem="the page has several sign-in forms and Scout cannot tell which one to use")
            out.password = with_user[0]
        out.username = next((u for u in users if u.form == out.password.form), None)
        return out
    per_form: dict[tuple[int, int], int] = {}
    for f in code_fields(fields, after_secret=after_secret):
        per_form[f.form] = per_form.get(f.form, 0) + 1
    if any(n > 1 for n in per_form.values()):        # split boxes (one digit each): never typed by Scout
        return Picked(split_code=True)
    otps = fields_for("otp", fields, after_secret=after_secret)
    if otps:
        if len({f.form for f in otps}) > 1:
            return Picked(problem="the page has one-time-code fields in several forms")
        out.otp = otps[0]
        return out
    if users:
        out.username = users[0]
    return out


# -- the submit rules ----------------------------------------------------------------------------------------------

SIGN_IN_WORDS = re.compile(r"(?<!\w)(sign ?in|log ?in|log on|continue|next|submit|verify|confirm|weiter|anmelden|"
                           r"einloggen|connexion|se connecter|suivant|iniciar sesion|entrar|siguiente|accedi|avanti|"
                           r"συνεχεια|επομενο|συνδεση|go|ok)(?!\w)")
NOT_SIGN_IN = re.compile(r"(?<!\w)(sign ?up|register\w*|create( an| your)? account|join|subscribe|newsletter|"
                         r"search|forgot\w*|reset|cancel|back|show( password)?|hide( password)?|google|facebook|"
                         r"apple|microsoft|github|passkey|registrieren|inscri\w*|regist\w*)(?!\w)")


def _says_sign_in(b: Button) -> bool:
    return bool(SIGN_IN_WORDS.search(b.text)) and not NOT_SIGN_IN.search(b.text)


@dataclass(frozen=True)
class SubmitRule:
    recognises: str
    test: Callable[[Button, Field], bool]
    by_words: bool = True               # False: recognised by its place only (used only where a password is sent)


SUBMIT_RULES: tuple[SubmitRule, ...] = (
    SubmitRule("the form's submit button saying sign in, next or continue",
               lambda b, f: b.submitter and b.form == f.form and _says_sign_in(b)),
    SubmitRule("a button beside the fields saying sign in, next or continue",
               lambda b, f: b.form == f.form and _says_sign_in(b)),
    SubmitRule("the form's submit button (a password or code step)",
               lambda b, f: b.submitter and b.form == f.form and f.form[1] >= 0 and not NOT_SIGN_IN.search(b.text),
               by_words=False),
)
# No rule matches and the form has no submit button of its own: Enter is pressed in the last field filled (a form
# submits on Enter), through the same gate. A form whose submit buttons all say something else (sign up, subscribe,
# search): refused, never Enter.


def submit_for(anchor: Field, buttons: list[Button], *, secret_step: bool = True) -> tuple[Button | None, str | None]:
    """The control that submits the anchor field's form, by SUBMIT_RULES: (the button, None); (None, None): press
    Enter in the field; (None, why): refused. A step that sends only a user name needs a control that says sign in,
    next or continue (a newsletter form with an email field is no sign-in)."""
    for rule in SUBMIT_RULES:
        if not rule.by_words and not secret_step:
            continue
        hit = [b for b in buttons if rule.test(b, anchor)]
        if hit:
            return hit[0], None
    if not secret_step or any(b.submitter and b.form == anchor.form for b in buttons if anchor.form[1] >= 0):
        return None, "Scout cannot tell which button of the form signs in"
    return None, None


# -- the outcome rules ---------------------------------------------------------------------------------------------

# Error words count only (a) while a password or code field is still on the page, (b) inside an alert region
# (role=alert, aria-live=assertive: Survey.alerts), (c) inside an element whose class or id says error, alert or
# invalid (Survey.class_alerts) while a password or code field is left, else only as a sign-in phrase there, or
# (d) as a sign-in-specific phrase anywhere (SIGN_IN_ERRORS). An informational box (alert-info, alert-success,
# notice...) is no alert region. "0 failed builds" on a dashboard is none of them.
ERROR_WORDS = re.compile(r"(?<!\w)(incorrect|invalid|wrong|not recogni[sz]ed|does ?n[o']?t match|do ?n[o']?t match|"
                         r"try again|failed|unknown (user|account|email)|no account|could ?n[o']?t sign|unable to sign|"
                         r"falsch|ungultig|fehlgeschlagen|incorrecto|incorrecta|invalido|errato|errata|"
                         r"λαθος|λανθασμεν\w*)(?!\w)")


SIGN_IN_ERRORS = re.compile(r"(?<!\w)((log ?in|sign ?in|authentication) (attempt )?(failed|unsuccessful|error)|"
                            r"(incorrect|wrong|invalid) (user ?name|e ?mail|password|credentials|login|passcode|code)|"
                            r"invalid (user ?name|e ?mail) or password|(user ?name|e ?mail) or password (is )?"
                            r"(incorrect|invalid|wrong)|(could ?n[o']?t|can ?n[o']?t|unable to) (sign|log) ?in|"
                            r"account (is )?(locked|disabled|suspended)|too many (failed )?(sign ?in |log ?in )?"
                            r"attempts|anmeldung fehlgeschlagen|falsches passwort|contrasena incorrecta|"
                            r"mot de passe incorrect|λαθος κωδικος)(?!\w)")


@dataclass(frozen=True)
class Facts:
    """What the page shows after the last submit."""
    secret_sent: bool           # a password or a one-time code was submitted in this sign-in
    password_field: bool        # a password field is still (or again) on the page
    error_text: bool            # error words appeared that were not on the page before the submit
    otp_field: bool             # a one-time-code field is on the page (code_fields: in a challenge form or not)
    path_changed: bool          # the page moved to another path ...
    same_site: bool             # ... on the entry's domains


@dataclass(frozen=True)
class OutcomeRule:
    signed_in: bool
    reason: str
    test: Callable[[Facts], bool]


OUTCOME_RULES: tuple[OutcomeRule, ...] = (
    OutcomeRule(False, "the site asked for no password or code after the user name (it may send a link by mail, "
                       "or the user name is not known)", lambda f: not f.secret_sent),
    OutcomeRule(False, "the site did not accept the credentials: the password field is still there, with an error",
                lambda f: f.password_field and f.error_text),
    OutcomeRule(False, "the site showed an error (such as incorrect or invalid) after the submit",
                lambda f: f.error_text),
    OutcomeRule(True, "the page moved to another path on the same site, with no password or code field",
                lambda f: f.path_changed and f.same_site and not f.password_field and not f.otp_field),
    OutcomeRule(True, "the password and code fields are gone and no error shows",
                lambda f: f.same_site and not f.password_field and not f.otp_field),
)
# Each rule is the first match for some facts (test_every_outcome_rule_is_reachable). Anything else, such as a code
# field shown again with words Scout does not know, is UNCLEAR: a failure.
UNCLEAR = "could not confirm the sign-in"


def outcome(facts: Facts) -> tuple[bool, str]:
    """The first rule of OUTCOME_RULES that matches; none: a failure, UNCLEAR."""
    for rule in OUTCOME_RULES:
        if rule.test(facts):
            return rule.signed_in, rule.reason
    return False, UNCLEAR


def new_errors(before: str, after: str, words: re.Pattern = ERROR_WORDS) -> bool:
    """Words of `words` on the page after the submit that were not there before it."""
    was = {m.group(0) for m in words.finditer(normalise(before))}
    return any(m.group(0) not in was for m in words.finditer(normalise(after)))


def sign_in_errors(before: "Survey", after: "Survey", *, fields_left: bool) -> bool:
    """Whether the page after a submit shows a sign-in error, by the three rules above (new since the submit)."""
    return ((fields_left and new_errors(before.text, after.text))
            or new_errors(before.alerts, after.alerts)
            or new_errors(before.class_alerts, after.class_alerts, ERROR_WORDS if fields_left else SIGN_IN_ERRORS)
            or new_errors(before.text, after.text, SIGN_IN_ERRORS))


# -- the attempt limit ---------------------------------------------------------------------------------------------

def failures(state: dict, site: str) -> list[dict]:
    """The sign-ins to `site` in this task that were tried and failed."""
    return [s for s in state.get("sign_ins", []) if s.get("site") == site and s.get("outcome") == "failed"]


def limit_reached(state: dict, site: str) -> dict | None:
    """The first failed attempt when ATTEMPT_LIMIT is reached (the next sign-in is refused), else None."""
    done = failures(state, site)
    return done[0] if len(done) >= ATTEMPT_LIMIT else None


# -- the page JS ---------------------------------------------------------------------------------------------------
# Runs in one frame. Tags each visible field and button with data-scout-cand (the survey's own random nonce and a
# number: a page Scout did not survey, such as one a script navigated to, cannot carry a tag that matches), returns
# their attributes and label texts (FORM_JS's helpers: never a field's value; a button's own caption is its name),
# where each form submits (the action attribute, resolved), the strings of the frames (src and title) and CAPTCHA
# widgets, and the page's text.

def _survey_js() -> str:
    from .browser.agent_tools import FORM_JS
    return "(nonce) => {" + FORM_JS + r"""
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none';
  };
  const forms = [...document.querySelectorAll('form')];
  const fIdx = (el) => { const f = _formOf(el); return f ? forms.indexOf(f) : -1; };
  let next = 1;
  const tag = (el) => {
    const k = nonce + '-' + next++;
    Element.prototype.setAttribute.call(el, 'data-scout-cand', k);
    return k;
  };
  const resolve = (a) => {
    if (a === null || a.trim() === '') return null;
    try { return new URL(a.trim(), document.baseURI).href; } catch (e) { return 'invalid:'; }
  };
  const skip = ['hidden', 'submit', 'button', 'reset', 'image', 'checkbox', 'radio', 'file', 'range', 'color'];
  const fields = [], buttons = [];
  for (const el of document.querySelectorAll('input, textarea')) {
    if (el.tagName === 'INPUT' && skip.includes(_inputType(el))) continue;
    if (!vis(el) || _has(el, 'disabled') || _has(el, 'readonly')) continue;
    const labels = el.labels ? [...el.labels].map(_ownText) : [];
    const names = [...labels, _attr(el, 'name'), _attr(el, 'id'), _attr(el, 'placeholder'), _attr(el, 'aria-label'),
                   ..._byIds(el), _attr(el, 'title')].map(_text).filter(Boolean);
    fields.push({k: tag(el), type: el.tagName === 'INPUT' ? (_inputType(el) || 'text') : 'textarea',
                 autocomplete: _text(_attr(el, 'autocomplete')).toLowerCase(), names: [...new Set(names)],
                 form: fIdx(el), required: _has(el, 'required') ||
                   (_attr(el, 'aria-required') || '').trim().toLowerCase() === 'true'});
  }
  // S5: checkboxes, radios, selects and file inputs: their names and whether they are required (never a value,
  // never whether a box is checked)
  const boxes = [];
  for (const el of document.querySelectorAll('input[type=checkbox i], input[type=radio i], input[type=file i], select')) {
    if (!vis(el) || _has(el, 'disabled')) continue;
    const labels = el.labels ? [...el.labels].map(_ownText) : [];
    const names = [...labels, _attr(el, 'name'), _attr(el, 'id'), _attr(el, 'aria-label'), ..._byIds(el),
                   _attr(el, 'title')].map(_text).filter(Boolean);
    boxes.push({k: tag(el), kind: el.tagName === 'SELECT' ? 'select' : _inputType(el), names: [...new Set(names)],
                form: fIdx(el), required: _has(el, 'required') ||
                  (_attr(el, 'aria-required') || '').trim().toLowerCase() === 'true'});
  }
  for (const el of document.querySelectorAll('button, input[type=submit], input[type=image], input[type=button], [role=button]')) {
    if (!vis(el) || _has(el, 'disabled')) continue;
    const t = el.tagName.toLowerCase(), ty = (_attr(el, 'type') || '').trim().toLowerCase();
    const submitter = (t === 'button' && (ty === '' || ty === 'submit')) || (t === 'input' && ['submit', 'image'].includes(ty));
    const f = _formOf(el);
    let action = null;
    if (f) action = resolve((submitter && _has(el, 'formaction')) ? _attr(el, 'formaction') :
                            (_has(f, 'action') ? _attr(f, 'action') : null));
    buttons.push({k: tag(el), names: ownNames(el), submitter, form: fIdx(el), action});
  }
  const formActions = forms.map(f => resolve(_has(f, 'action') ? _attr(f, 'action') : null));
  const frames = [...document.querySelectorAll('iframe, frame')].map(f => (_attr(f, 'src') || '') + ' ' + (_attr(f, 'title') || ''));
  let widgets = 0;
  try {
    widgets = document.querySelectorAll('.g-recaptcha, .h-captcha, .cf-turnstile, [data-sitekey], [id*=captcha i], ' +
                                        '[class*=captcha i], [name*=captcha i]').length;
  } catch (e) { widgets = 0; }
  // alert regions: role=alert or aria-live=assertive (alerts), and elements whose class or id says error, alert or
  // invalid (classAlerts); an informational one (alert-info, alert-success, notice, ...) is neither
  const INFO = new Set(['alert-info', 'alert-success', 'alert-primary', 'alert-secondary', 'alert-light', 'alert-dark',
                        'notice', 'info', 'success']);
  const informational = (e) => [...e.classList].some(c => INFO.has(c.toLowerCase()));
  let alerts = '', classAlerts = '';
  try {
    const strong = [...document.querySelectorAll('[role=alert], [aria-live=assertive]')]
      .filter(e => vis(e) && !informational(e));
    const weak = [...document.querySelectorAll('[class*=error i], [id*=error i], [class*=alert i], [id*=alert i], ' +
                                               '[class*=invalid i], [id*=invalid i]')]
      .filter(e => vis(e) && !informational(e) && !strong.includes(e));
    alerts = strong.map(e => _text(e.innerText || '')).join(' \n ').slice(0, 4000);
    classAlerts = weak.map(e => _text(e.innerText || '')).join(' \n ').slice(0, 4000);
  } catch (e) { alerts = ''; classAlerts = ''; }
  return {fields, buttons, boxes, formActions, frames, widgets, alerts, classAlerts, title: document.title || '',
          text: _text(document.body ? document.body.innerText : '').slice(0, 6000)};
}
"""


SURVEY_JS = _survey_js()


def _live_js() -> str:
    """Read at the moment of typing or submitting, on the element itself (its own document): the document's URL,
    whether the element is still in it, and where, how and into which window its form submits now (the submitter's
    formaction, formmethod and formtarget, else the form's action, method and target, else <base target>, by
    getAttribute; a script may have changed them since the survey), and the same of every submitter. Never a
    value."""
    from .browser.agent_tools import FORM_JS
    return "(el, btn) => {" + FORM_JS + r"""
  const doc = el.ownerDocument;
  const out = {doc: doc ? doc.URL : null, connected: !!el.isConnected, form: false, action: null, method: null};
  const form = _formOf(el);
  if (!form) return out;
  out.form = true;
  let sub = null;
  if (btn) {
    const t = btn.tagName.toLowerCase(), ty = (_attr(btn, 'type') || '').trim().toLowerCase();
    if (((t === 'button' && (ty === '' || ty === 'submit')) || (t === 'input' && ['submit', 'image'].includes(ty)))
        && _formOf(btn) === form) sub = btn;
  }
  const pick = (a) => (sub && _has(sub, 'form' + a)) ? _attr(sub, 'form' + a) : (_has(form, a) ? _attr(form, a) : null);
  const resolve = (a) => {
    if (a === null || a.trim() === '') return doc.URL;
    try { return new URL(a.trim(), doc.baseURI).href; } catch (e) { return 'invalid:'; }
  };
  const m = pick('method');
  out.method = m === null ? null : m.trim().toLowerCase();
  out.action = resolve(pick('action'));
  // where the response opens: the submitter's formtarget, else the form's target, else the document's <base target>
  // (a new tab is a page Scout did not open and does not watch the way it watches its own)
  const base = doc.querySelector('base[target]');
  const t = pick('target');
  out.target = (t !== null ? t : (base ? (_attr(base, 'target') || '') : '')).trim().toLowerCase();
  // every submitter of the form that is not disabled, visible or not (a 1x1 button is still the default button):
  // its own formaction and formmethod, when it has them
  out.submitters = [];
  const isSub = (b) => { const t = b.tagName.toLowerCase(), ty = (_attr(b, 'type') || '').trim().toLowerCase();
    return (t === 'button' && (ty === '' || ty === 'submit')) || (t === 'input' && ['submit', 'image'].includes(ty)); };
  const all = new Set([...doc.querySelectorAll('button, input')].filter(b => _formOf(b) === form));
  for (const b of all) {
    if (!isSub(b) || _has(b, 'disabled')) continue;
    out.submitters.push({action: _has(b, 'formaction') ? resolve(_attr(b, 'formaction')) : null,
                         method: _has(b, 'formmethod') ? (_attr(b, 'formmethod') || '').trim().toLowerCase() : null,
                         target: _has(b, 'formtarget') ? (_attr(b, 'formtarget') || '').trim().toLowerCase() : null});
  }
  return out;
}
"""


LIVE_JS = _live_js()


def _request_submit_js() -> str:
    """Submit the element's form with no submitter (its own method and action), by the prototype's method (a page's
    own `form.requestSubmit` or a control named `requestSubmit` cannot stand in for it)."""
    from .browser.agent_tools import FORM_JS
    return "(el) => {" + FORM_JS + r"""
  const form = _formOf(el);
  if (!form) return false;
  HTMLFormElement.prototype.requestSubmit.call(form);
  return true;
}
"""


REQUEST_SUBMIT_JS = _request_submit_js()


def _page_facts_js() -> str:
    from .browser.agent_tools import FORM_JS
    return "() => {" + FORM_JS + "\n  return pageFacts();\n}"


PAGE_FACTS_JS = _page_facts_js()


def captcha_seen(raw_text: str, title: str, frame_strings: list[str], widgets: int) -> bool:
    """A CAPTCHA or bot check (the detection the vision tools and the search engines use): a widget, a frame that
    names one, or challenge wording on the page."""
    from .tools.search import BLOCK_TEXT
    from .vision import CAPTCHA_WORDS
    return (widgets > 0 or any(CAPTCHA_WORDS.search(s) for s in frame_strings if s.strip())
            or bool(BLOCK_TEXT.search(raw_text)) or bool(re.search(r"captcha|are you a robot", title, re.I)))


async def survey(page: Any, domains: tuple[str, ...], *, after_secret: bool = False) -> Survey:
    """The page as sign_in sees it. The main frame's URL must pass the domain check; another frame's fields count only
    when its own URL passes it too; a form whose target (or a button whose formaction) fails it is a problem. The
    elements are tagged with a fresh random nonce."""
    nonce = "c" + secrets.token_hex(8)
    out = Survey(url=page.url)
    out.problem = url_problem(page.url, domains)
    if out.problem:
        return out
    main = page.main_frame
    for i, fr in enumerate(list(page.frames)):
        passes = fr is main or url_problem(fr.url, domains) is None
        if fr is not main:
            from .vision import CAPTCHA_WORDS
            if CAPTCHA_WORDS.search(fr.url or ""):
                out.captcha = True
        try:
            raw = await fr.evaluate(SURVEY_JS, nonce)
        except Exception:  # noqa: BLE001 - a frame that went away or refuses scripts: its fields do not count
            continue
        if not isinstance(raw, dict):
            continue
        if captcha_seen(raw.get("text") or "", raw.get("title") or "", raw.get("frames") or [],
                        int(raw.get("widgets") or 0)):
            out.captcha = True
        if not passes:
            if any(f.get("type") == "password" for f in raw.get("fields") or []):
                out.foreign_password = True
            continue
        if fr is main:
            out.text = raw.get("text") or ""
        out.alerts += (" \n " if out.alerts else "") + str(raw.get("alerts") or "")
        out.class_alerts += (" \n " if out.class_alerts else "") + str(raw.get("classAlerts") or "")
        for f in raw.get("fields") or []:
            out.fields.append(Field(k=str(f["k"]), type=str(f.get("type") or "text"),
                                    autocomplete=str(f.get("autocomplete") or ""),
                                    names=tuple(str(n) for n in f.get("names") or ()), form=(i, int(f.get("form", -1))),
                                    frame=fr, required=bool(f.get("required"))))
        for b in raw.get("boxes") or []:
            out.boxes.append(Box(k=str(b["k"]), kind=str(b.get("kind") or ""),
                                 names=tuple(str(n) for n in b.get("names") or ()), form=(i, int(b.get("form", -1))),
                                 required=bool(b.get("required")), frame=fr))
        for b in raw.get("buttons") or []:
            out.buttons.append(Button(k=str(b["k"]), names=tuple(str(n) for n in b.get("names") or ()),
                                      submitter=bool(b.get("submitter")), form=(i, int(b.get("form", -1))),
                                      action=b.get("action"), frame=fr))
        for j, a in enumerate(raw.get("formActions") or []):
            out.form_actions[(i, j)] = a
    return out


# -- the sign-in itself ---------------------------------------------------------------------------------------------

@dataclass
class Result:
    signed_in: bool
    outcome: str                     # signed-in | failed | refused | handed-off
    reason: str = ""
    next: str = ""
    gate: str | None = None          # the Q8 gate of a refusal
    submitted: bool = False          # something was submitted (an attempt that counts toward ATTEMPT_LIMIT)
    handoff: dict | None = None      # hand_to_human's arguments, when it ends in a hand-off

    def for_model(self) -> dict:
        if self.signed_in:
            return {"signed_in": True}
        return {"signed_in": False, "reason": self.reason, "next": self.next}


NEXT_HAND_OFF = "hand_to_human: a person signs in through the live view or the browser window"
NEXT_FAILED = ("Do not try again in this task. The person checks the vault entry (`python -m scout vault add SITE "
               "--replace`) or signs in by hand-off: hand_to_human.")


BLOCKED = ("the page tried to send the credentials to another site during the sign-in; Scout blocked the request "
           "and stopped")


def refused(reason: str, next_: str = NEXT_HAND_OFF, gate: str | None = None) -> Result:
    return Result(False, "refused", reason, next_, gate=gate)


class Stop(Exception):
    """Ends a sign-in with a Result (never an exception's text)."""

    def __init__(self, result: Result):
        super().__init__(result.reason)
        self.result = result


# -- the request guard ---------------------------------------------------------------------------------------------

def _json_unescape(text: str) -> str:
    out = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text)
    return re.sub(r"\\([\"\\/])", r"\1", out)


DECODINGS: tuple[Callable[[str], str], ...] = (unquote, unquote_plus, html.unescape, _json_unescape)
DECODE_ROUNDS = 3


def variants(text: str) -> set[str]:
    """The text as sent and as every decoding (percent, percent with + for space, HTML entities, JSON escapes) and
    their combinations, up to DECODE_ROUNDS deep, can read it: whichever way a page encodes a secret, one of these
    holds it as typed."""
    out, frontier = {text}, {text}
    for _ in range(DECODE_ROUNDS):
        new = set()
        for t in frontier:
            for f in DECODINGS:
                try:
                    u = f(t)
                except Exception:  # noqa: BLE001
                    continue
                if u not in out:
                    new.add(u)
        if not new:
            break
        out |= new
        frontier = new
    return out


class RequestGuard:
    """For the rest of a task once it has run sign_in for a site: any request that carries the entry's password, a
    code computed for it or its seed (never the user name: it is no secret to the site's neighbours), in its URL, its
    body or any header, raw or in any encoding (`variants`), to a host off the entry's domains (sitematch's rule,
    `url_problem`), is aborted. While a sign-in runs (`active`), a body that cannot be read counts as carrying one;
    after it, such a body passes (the guard stays light for ordinary research: it still blocks every readable
    secret).

    It runs in two places on the browser (BrowserRunner.add_guard): a route on every context the task's browser opens
    (site-profile switches too), and a CDP Fetch interception on every page, which also sees each hop of a redirect
    (a 307 or 308 resends the body; Playwright's routes never see a redirect's next hop). The request always leaves
    from the browser itself: nothing is fetched by Playwright's driver (that would leave from another machine and
    outside Tor). `judge` is the one decision; blocks are counted, and those outside a running sign-in are queued
    (`pending`) for the agent to record as denial hints."""

    def __init__(self, site: str, domains: tuple[str, ...] | list[str], excluded: tuple[str, ...] | list[str] = ()):
        self.site, self.domains = site, tuple(domains)
        self.excluded = tuple(excluded)      # S5: subdomains the user excluded (SCOUT_SIGNUP_EXCLUDE): off-site too
        self._values: set[str] = set()
        self._codes: set[str] = set()
        self._code_rx: re.Pattern | None = None
        self._lock = threading.Lock()
        self.blocks = 0
        self.active = False                  # a sign-in is running (its own refusal names the block)
        self.pending: list[tuple[str, bool]] = []   # blocked outside a sign-in (URL, body unread): denial hints

    def __repr__(self) -> str:
        return f"RequestGuard({self.site!r}, <{len(self._values) + len(self._codes)} hidden>)"

    def add(self, value: Any, kind: str = "password") -> None:
        """kind: password | seed | code (a user name is not watched for)."""
        if not isinstance(value, str) or not value:
            return
        with self._lock:
            if kind == "code" and value.isdigit():
                self._codes.add(value)
                self._code_rx = re.compile(r"(?<!\d)(" + "|".join(sorted(self._codes)) + r")(?!\d)")
            elif kind == "seed":
                compact = re.sub(r"[\s=]", "", value)
                self._values |= {v for v in {value, compact, compact.upper(), compact.lower()} if v}
            elif kind != "username":
                self._values.add(value)

    def carries(self, text: Any) -> bool:
        if not isinstance(text, str) or not text:
            return False
        with self._lock:
            values, rx = tuple(self._values), self._code_rx
        if not values and rx is None:
            return False
        for t in variants(text):
            if any(v in t for v in values) or (rx is not None and rx.search(t)):
                return True
        return False

    def off_site(self, url: str) -> bool:
        """The request goes off the entry's domains (`url_problem`), or to one of `excluded` or a subdomain of one
        (S5: an excluded subdomain of the site counts as another site)."""
        if url_problem(url, self.domains) is not None:
            return True
        host = sitematch.host_of(str(url))
        return any(sitematch.host_matches(host, x) for x in self.excluded)

    def judge(self, url: str, headers: Any, body: str | None) -> bool:
        """True: abort this request. `headers` a dict or (name, value) pairs; `body` None when it could not be
        read. A body that cannot be read counts as carrying a secret only while a sign-in is running (`active`: the
        strict guard); afterwards it passes (an ordinary upload to another site), and the readable parts are still
        checked."""
        try:
            off = self.off_site(url)
            if not off:
                return False
            pairs = list(headers.items()) if isinstance(headers, dict) else list(headers or [])
            unread = body is None and self.active
            carried = (unread or self.carries(url) or self.carries(body)
                       or any(self.carries(f"{k}: {v}") or self.carries(str(v)) for k, v in pairs))
        except Exception:  # noqa: BLE001 - a request Scout cannot judge, off the entry's domains: aborted
            carried, unread = True, True
        if carried:
            self._count(url, unread)
        return carried

    def judge_socket(self, url: str) -> bool:
        """True: close this WebSocket: its URL carries a secret (raw or decoded) to a host off the entry's domains
        (ws and wss are checked as http and https)."""
        try:
            as_http = re.sub(r"(?i)^ws(s?)://", r"http\1://", str(url))
            carried = self.off_site(as_http) and self.carries(str(url))
        except Exception:  # noqa: BLE001
            carried = True
        if carried:
            self._count(url, False)
        return carried

    def _count(self, url: Any, unread: bool) -> None:
        with self._lock:
            self.blocks += 1
            if not self.active:
                self.pending.append((str(url)[:300], unread))

    def drain(self) -> list[tuple[str, bool]]:
        """The requests blocked outside a sign-in since the last drain: (URL, whether only because its body could
        not be read)."""
        with self._lock:
            out, self.pending = self.pending, []
        return out

    async def route(self, route: Any, request: Any) -> None:
        """The context route (Playwright): judge, then abort or hand on to the other routes."""
        try:
            try:
                buf = request.post_data_buffer
                if buf is None:           # a POST (or another method with a body) whose body Playwright does not
                    method = str(getattr(request, "method", "GET") or "GET").upper()   # have (a file, a stream)
                    body = "" if method in ("GET", "HEAD", "OPTIONS") else None
                else:
                    body = buf.decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 - a body that cannot be read may carry anything
                body = None
            try:
                headers = await request.all_headers()
            except Exception:  # noqa: BLE001
                headers = dict(request.headers or {})
            if self.judge(request.url, headers, body):
                await route.abort("blockedbyclient")
                return
        except Exception:  # noqa: BLE001 - fall through to the other handlers
            pass
        try:
            await route.fallback()
        except Exception:  # noqa: BLE001 - the request was already handled or the page went away
            pass


def cdp_request_body(request: dict) -> str | None:
    """A CDP Fetch request's body as text: the postDataEntries' bytes, else postData; None when any part of it is
    not included (an entry without bytes: a file, a blob, a stream; or hasPostData with nothing to read): it could
    carry anything. postData alone is not trusted while an entry lacks its bytes (Chromium leaves such parts out of
    postData)."""
    entries = request.get("postDataEntries")
    if entries:
        if not isinstance(entries, list) or any(not isinstance(e, dict) or e.get("bytes") is None for e in entries):
            return None
        try:
            return "".join(base64.b64decode(e["bytes"]).decode("utf-8", "replace") for e in entries)
        except Exception:  # noqa: BLE001
            return None
    if request.get("postData") is not None:
        return str(request["postData"])
    return None if request.get("hasPostData") else ""


def target_problem(target: Any) -> str | None:
    """None when a form's response opens in its own window (no target, or `_self`); else why not. A new tab or
    another window (`_blank`, a name, `_parent`, `_top`) is a page Scout did not open: its requests and redirects are
    not watched the way Scout's own page is, so credentials are never sent into one."""
    if target is None or str(target).strip().lower() in ("", "_self"):
        return None
    return f"opens its answer in another window or tab (target={str(target)[:30]!r}); Scout does not send " \
           "credentials there"


class SignIn:
    """One sign-in on the browser's current page with one vault entry. Runs the browser steps on the runner's loop
    and the approval gate (`approve`, the agent's `_gate`) on the caller's thread.

    Time of check and time of use: the survey's findings are not trusted at the moment of typing. Immediately before
    every fill and every submit, on the browser's loop and in the same step as the action, the page's URL, the
    target frame's URL and the element's own document's URL pass the domain check again, and where and how the form
    submits is read again from the live page (a script may change them, even from the user-name field's input
    handler). The element is used by its handle, which is bound to the document it was found in: a page a script
    navigated to (even one that copies the tags) is never typed into. A sign-in form that sends a password or a code
    by GET (an absent method is GET) is refused. And for the whole sign-in, a request guard on the browser context
    aborts any request that carries one of the secrets to a host off the entry's domains."""

    def __init__(self, runner: Any, entry: Any, approve: Callable[[Action], bool], *,
                 otp: Callable[[Any], str] | None = None, secrets: Any = None, guard: RequestGuard | None = None):
        from . import redact, vault
        self.r, self.entry, self.approve = runner, entry, approve
        self.otp = otp or vault.otp_now
        self.domains = tuple(entry.domains)
        self.secrets = secrets if secrets is not None else redact.Secrets()
        self.guard = guard if guard is not None else RequestGuard(entry.site, self.domains)
        self.secret_sent = False
        self.submitted = False
        self._blocks_at_start = self.guard.blocks
        self._filled: list[Any] = []         # the handles filled in the current step (cleared on a failure)
        self._every_filled: list[Any] = []   # every handle filled in this sign-in (emptied when it fails)

    @property
    def blocked(self) -> bool:
        """The request guard stopped a request carrying a secret elsewhere since this sign-in began."""
        return self.guard.blocks > self._blocks_at_start

    def _remember(self) -> None:
        """The secrets this sign-in may use, known to the task's scrubber (scout/redact.py) and to the request guard
        before anything is typed."""
        self.secrets.add(self.entry.username, "username")
        self.secrets.add(self.entry.password, "password")
        self.secrets.add(self.entry.otp_seed, "seed")
        self.guard.add(self.entry.password, "password")
        self.guard.add(self.entry.otp_seed, "seed")

    def _watch(self) -> None:
        """The request guard on the browser, for the rest of the task (never removed): on this context and every
        later one, and on every page by CDP. Raises when the current page is not watched (nothing is typed)."""
        self.r.add_guard(self.guard)
        if not self.r.run(self.r.guard_ready(), timeout=30):
            raise RuntimeError("the page's requests are not watched")

    # browser pieces (on the runner's loop)
    def _survey(self) -> Survey:
        async def go():
            page = await self.r._ensure()
            return await survey(page, self.domains, after_secret=self.secret_sent)
        return self.r.run(go(), timeout=60)

    def _live_problem(self, live: Any, secret_step: bool) -> Result | None:
        """What the element's own document and its form say at the moment of use."""
        if not isinstance(live, dict) or not live.get("connected"):
            return refused("the sign-in page changed while Scout was filling it", "browser_read, then sign_in again "
                           "or hand_to_human")
        why = url_problem(live.get("doc"), self.domains)
        if why:
            return refused(f"the page changed while Scout was filling it: {why}", gate="sign-in-domain")
        if live.get("form"):
            why = url_problem(live.get("action"), self.domains)
            if why:
                return refused(f"the sign-in form submits to another place: {why}", gate="sign-in-domain")
            if secret_step and live.get("method") != "post":
                return refused("the sign-in form sends with GET (no method=\"post\"): the password or code would "
                               "go into the address, where histories and logs keep it", "hand_to_human")
            why = target_problem(live.get("target"))
            if why:
                return refused(f"the sign-in form {why}", "hand_to_human")
            subs = live.get("submitters")
            if not isinstance(subs, list):
                return refused("Scout could not read the sign-in form's buttons", "hand_to_human")
            for b in subs:            # a page with such a button (hidden or not) is not trusted with a password
                a = b.get("action") if isinstance(b, dict) else "invalid:"
                if a is not None and url_problem(a, self.domains):
                    return refused(f"a button of the sign-in form submits to another place: "
                                   f"{url_problem(a, self.domains)}", gate="sign-in-domain")
                why = target_problem(b.get("target") if isinstance(b, dict) else "invalid")
                if why:
                    return refused(f"a button of the sign-in form {why}", "hand_to_human")
                m = b.get("method") if isinstance(b, dict) else "invalid"
                if secret_step and m is not None and m != "post":
                    return refused("a button of the sign-in form sends with another method than POST "
                                   f"(formmethod={str(m)[:20]!r})", "hand_to_human")
        return None

    async def _checked(self, target: Field, button: Button | None, *, secret_step: bool) -> tuple[Any, Any]:
        """At the moment of use: the page's and the frame's URL pass the domain check, the request guard blocked
        nothing, the element is found in its frame (by this survey's tag) and its own document and form pass
        `_live_problem`. Returns the element's handle and the button's (bound to their documents)."""
        page = await self.r._ensure()
        for u in (page.url, target.frame.url):
            why = url_problem(u, self.domains)
            if why:
                raise Stop(refused(f"the page changed while Scout was signing in: {why}", gate="sign-in-domain"))
        if self.blocked:
            raise Stop(refused(BLOCKED, gate="sign-in-domain"))
        h = await target.frame.query_selector(f'[data-scout-cand="{target.k}"]')
        bh = None
        if button is not None:
            bh = await button.frame.query_selector(f'[data-scout-cand="{button.k}"]')
        if h is None or (button is not None and bh is None):
            raise Stop(refused("the sign-in page changed while Scout was filling it", "browser_read, then sign_in "
                               "again or hand_to_human"))
        problem = self._live_problem(await h.evaluate(LIVE_JS, bh), secret_step)
        if problem is None and bh is not None:
            here = await bh.evaluate("(el) => ({doc: el.ownerDocument ? el.ownerDocument.URL : null, "
                                     "connected: !!el.isConnected, form: false})")
            problem = self._live_problem(here, False)
        if problem is not None:
            raise Stop(problem)
        return h, bh

    @staticmethod
    def _check_input() -> None:
        if why := input_guard.problem():
            raise Stop(refused(why))

    def _fill(self, f: Field, value: Callable[[], str], what: str, button: Button | None, secret_step: bool) -> None:
        async def go():
            h, _ = await self._checked(f, button, secret_step=secret_step)
            await h.evaluate("el => Element.prototype.setAttribute.call(el, 'data-scout-secret', '1')")
            text = value()
            self._check_input()
            self._filled.append(h)
            self._every_filled.append(h)
            await h.fill(text, timeout=input_guard.timeout_ms(FILL_TIMEOUT_MS))
        try:
            self.r.run(go(), timeout=max(30, FILL_TIMEOUT_MS / 1000 + 10))
        except Stop:
            raise
        except Exception:  # noqa: BLE001 - never an exception's text: it could quote what was typed
            raise Stop(refused(f"could not fill the {what} field", NEXT_HAND_OFF)) from None

    def _clear(self, every: bool = False) -> None:
        """Empty the fields filled in this step (`every`: in this whole sign-in) that are still in their page, by
        their handles (never a page a script navigated to)."""
        handles, self._filled = (self._every_filled if every else self._filled), []
        if every:
            self._every_filled = []

        async def go():
            for h in handles:
                try:
                    if not await h.evaluate("el => el.isConnected"):
                        continue
                    await h.fill("", timeout=2000)
                except Exception:  # noqa: BLE001 - best effort: a page that went away keeps nothing of ours
                    pass
        try:
            self.r.run(go(), timeout=30)
        except Exception:  # noqa: BLE001
            pass

    def _facts(self, target: Field | Button) -> dict | None:
        """What the approval gate is told: the element's names and form (FORM_FACTS_JS) and the page's facts from
        every frame (R0: a card field in the main page counts when the sign-in form is in a frame). None when the
        element's or any live frame's facts could not be read: the caller refuses (fail closed)."""
        from .browser.agent_tools import FORM_FACTS_JS, with_frames

        async def page_facts(fr: Any) -> dict | None:
            for attempt in (1, 2):
                try:
                    pf = await fr.evaluate(PAGE_FACTS_JS)
                    if isinstance(pf, dict) and isinstance(pf.get("controls"), list):
                        return pf
                except Exception:  # noqa: BLE001 - tried again once (a frame between two documents)
                    pass
                if fr.is_detached():
                    return {"controls": [], "frames": []}       # gone: nothing of it is on the page
                await asyncio.sleep(0.3)
            return None

        async def go():
            page = await self.r._ensure()
            h = await target.frame.query_selector(f'[data-scout-cand="{target.k}"]')
            if h is None:
                return None
            facts = await h.evaluate(FORM_FACTS_JS)
            if not isinstance(facts, dict) or not isinstance(facts.get("page"), dict) or \
                    not isinstance(facts["page"].get("controls"), list):
                return None
            controls, hosts = list(facts["page"]["controls"]), list(facts["page"].get("frames") or [])
            for fr in list(page.frames):
                if fr is target.frame:
                    continue
                pf = await page_facts(fr)
                if pf is None:
                    return None
                controls += pf["controls"]
                hosts += [x for x in pf.get("frames") or [] if x]
            facts["page"] = {"controls": controls, "frames": list(dict.fromkeys(hosts))}
            return with_frames(facts, page)
        try:
            return self.r.run(go(), timeout=60)
        except Exception:  # noqa: BLE001
            return None

    def _press(self, button: Button | None, anchor: Field, secret_step: bool) -> None:
        async def go():
            page = await self.r._ensure()
            h, bh = await self._checked(anchor, button, secret_step=secret_step)
            self._check_input()
            self.submitted = True                     # from here on, the attempt counts (ATTEMPT_LIMIT)
            if bh is not None:
                await bh.click(timeout=input_guard.timeout_ms(LOAD_TIMEOUT_MS))
            elif anchor.form[1] >= 0:
                # never Enter in a form: Enter submits with the form's default button, which may be a hidden one
                # with a formaction or formmethod of its own. requestSubmit() with no submitter uses the form's own
                # method and action, which _checked has just read.
                if not await h.evaluate(REQUEST_SUBMIT_JS):
                    raise Stop(refused("could not submit the sign-in form", NEXT_HAND_OFF))
            else:                                     # fields outside any form (a script sends them): Enter
                await h.press("Enter", timeout=input_guard.timeout_ms(LOAD_TIMEOUT_MS))
            for state in ("domcontentloaded", "load"):
                try:
                    await page.wait_for_load_state(state, timeout=LOAD_TIMEOUT_MS)
                except Exception:  # noqa: BLE001 - a page that keeps loading is read as it is
                    pass
            await asyncio.sleep(SETTLE_SECONDS)
        try:
            self.r.run(go(), timeout=max(60, 3 * LOAD_TIMEOUT_MS / 1000 + 10))
        except Stop:
            raise
        except Exception:  # noqa: BLE001
            raise Stop(refused("could not submit the sign-in form", NEXT_HAND_OFF)) from None

    # the steps
    def _gate(self, s: Survey, anchor: Field, button: Button | None) -> None:
        """The submit's own checks: where the form submits passes the domain check, and the approval gate approves
        it as a sign-in (a payment or identity page still goes to the person). Facts that cannot be read: refused."""
        target = button.action if button is not None else s.form_actions.get(anchor.form)
        if target is not None and url_problem(target, self.domains):
            raise Stop(refused(f"the sign-in form submits to another place: {url_problem(target, self.domains)}",
                               gate="sign-in-domain"))
        facts = self._facts(button or anchor)
        if facts is None:
            raise Stop(refused("Scout could not read the page's facts (whether it is a payment or identity page), "
                               "so it does not sign in on it", "hand_to_human"))
        names = tuple(dict.fromkeys(n for n in ((*button.names,) if button else ()) + tuple(facts.get("names") or ())
                                    if n))
        from .browser.agent_tools import form_facts
        caption = button.names[0] if button is not None and button.names else "Enter"
        action = Action(summary=self._summary(caption, s.url), url=s.url, names=names,
                        form=form_facts(facts.get("form")), kind=self.KIND)
        action = page_action(action, facts.get("page"))
        try:
            if not self.approve(action):
                raise Stop(self._not_approved())
        except input_guard.Stopped as e:
            raise Stop(refused(str(e))) from None

    KIND = "sign-in"                     # the action class the submit declares (scout/approvals.py)

    def _summary(self, caption: str, url: str) -> str:
        return f'Sign in to {self.entry.site} ("{caption}") on {url}'

    def _not_approved(self) -> Result:
        return refused("the approval gate did not approve the sign-in's submit (a payment or identity page goes to "
                       "the person)", "hand_to_human, or ask the person to approve it when asked")

    def _handoff(self, s: Survey, reason: str, steps: list[str]) -> Stop:
        return Stop(Result(False, "handed-off", reason, "a person takes over (the task waits for them)",
                           submitted=self.submitted,
                           handoff={"reason": reason, "url": s.url, "steps": steps}))

    def _captcha(self, s: Survey) -> Stop:
        return self._handoff(s, f"Sign-in to {self.entry.site}: the page shows a CAPTCHA or bot check, which Scout "
                                "never solves. A person solves it and signs in.",
                             ["Open the URL in the live view or the browser window", "Solve the check",
                              "Sign in", "Resume the task"])

    def _code_handoff(self, s: Survey, why: str = "the vault entry has no seed for one") -> Stop:
        return self._handoff(s, f"Sign-in to {self.entry.site}: the site asks for a one-time code, and {why}. "
                                "Enter the code sent to you.",
                             ["Open the URL in the live view or the browser window",
                              "Enter the code sent to you (by app, text or mail)", "Submit it", "Resume the task"])

    def _code(self) -> str:
        code = self.otp(self.entry)
        self.secrets.add(code, "code")
        self.guard.add(code, "code")
        return code

    def _step(self, s: Survey, p: Picked) -> str:
        """Fill and submit one step; returns what was sent (user | password | otp)."""
        entry = self.entry
        if p.password is not None:
            fill = ([(p.username, lambda: entry.username, "user name")] if p.username is not None else []) + \
                   [(p.password, lambda: entry.password, "password")]
            sent = "password"
        elif p.otp is not None:
            if not entry.otp_seed:
                raise self._code_handoff(s)
            fill = [(p.otp, self._code, "one-time code")]
            sent = "otp"
        else:
            fill = [(p.username, lambda: entry.username, "user name")]
            sent = "user"
        secret_step = sent != "user"
        anchor = fill[-1][0]
        button, problem = submit_for(anchor, s.buttons, secret_step=secret_step)
        if problem:
            raise Stop(refused(problem, "hand_to_human"))
        self._gate(s, anchor, button)
        self._filled = []
        try:
            for f, value, what in fill:           # each fill checks the page again (a script may have moved it)
                self._fill(f, value, what, button, secret_step)
            self._press(button, anchor, secret_step)
        except Stop:
            self._clear()
            raise
        self._filled = []
        if sent in ("password", "otp"):
            self.secret_sent = True
        return sent

    def run(self) -> Result:
        self._remember()
        try:
            self._watch()
        except Exception:  # noqa: BLE001 - without the guard, nothing is typed
            return refused("Scout could not watch the page's requests during the sign-in, so it does not sign in",
                           "hand_to_human")
        self.guard.active = True
        try:
            r = self._run()
        except Stop as e:
            r = e.result
        except Exception:  # noqa: BLE001 - never an exception's text; a submitted attempt counts as failed
            r = refused("the browser failed before anything was submitted", "browser_read, then sign_in again or "
                        "hand_to_human")
            if self.submitted:
                r = Result(False, "failed", "the browser failed during the sign-in", NEXT_FAILED)
        if self.blocked:                      # the page tried to send a secret elsewhere: never a success
            r = refused(BLOCKED, gate="sign-in-domain")
        if not r.signed_in:                   # before anything else: no filled field is left for a script to send
            self._clear(every=True)
        self.guard.active = False
        r.submitted = r.submitted or self.submitted
        if r.submitted and r.outcome == "refused":     # anything that ends a sign-in after a submit is a failure
            r.outcome, r.next = "failed", NEXT_FAILED
        return r

    def _run(self) -> Result:
        sent: list[str] = []
        before: Survey | None = None
        for i in range(STEP_LIMIT + 1):
            s = self._survey()
            if s.problem:
                raise Stop(refused(s.problem, gate="sign-in-domain"))
            if s.captcha:
                raise self._captcha(s)
            p = pick(s.fields, after_secret=self.secret_sent)
            if p.split_code:                  # one box per digit: a person enters the code
                raise self._code_handoff(s, "it is asked in several boxes, which Scout does not fill")
            if before is not None:
                left = bool(s.passwords()) or bool(code_fields(s.fields))
                errors = sign_in_errors(before, s, fields_left=left)
                wants = (p.otp is not None and "otp" not in sent) or \
                        (p.password is not None and "password" not in sent) or \
                        (p.username is not None and p.password is None and not sent)
                if errors or not wants or p.problem:
                    return self._outcome(before, s, errors)
            elif p.problem:
                raise Stop(refused(p.problem, "hand_to_human"))
            if p.password is None and p.otp is None and p.username is None:
                if s.foreign_password:
                    raise Stop(refused("the sign-in form is in a frame of another site", gate="sign-in-domain"))
                raise Stop(refused("no sign-in form on this page (it may already be signed in: browser_read shows "
                                   "the page)", "browser_read, or browser_open the site's sign-in page and sign_in"))
            if i == STEP_LIMIT:
                break
            before = s
            sent.append(self._step(s, p))
        return Result(False, "failed", f"the sign-in did not end within {STEP_LIMIT} steps", NEXT_FAILED,
                      submitted=self.submitted)

    def _outcome(self, before: Survey, after: Survey, errors: bool) -> Result:
        """The outcome rules. A one-time-code field left on the page (code_fields: by autocomplete or OTP wording,
        in a challenge form or not) is never a success: with no error shown, a hand-off for the code when the entry
        has no seed or Scout would not type into that field, else "could not confirm"."""
        same = url_problem(after.url, self.domains) is None
        codes = code_fields(after.fields)
        facts = Facts(secret_sent=self.secret_sent, password_field=bool(after.passwords()), error_text=errors,
                      otp_field=bool(codes),
                      path_changed=urlsplit(after.url).path != urlsplit(before.url).path, same_site=same)
        ok, why = outcome(facts)
        if ok:
            return Result(True, "signed-in", why, submitted=True)
        if codes and why == UNCLEAR and same and not facts.password_field:
            if not self.entry.otp_seed:
                return self._code_handoff(after).result
            if not fields_for("otp", after.fields, after_secret=True):
                return self._code_handoff(after, "its field is not one Scout types a code into").result
        return Result(False, "failed", why, NEXT_FAILED, submitted=self.submitted)
