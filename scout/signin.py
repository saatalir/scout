"""V2 S3: `sign_in`. Scout's own code signs in to a site in the vault; the model never sees a credential.

    sign_in(site?)     the vault entry by its name, else the one whose domain the browser's page is on

What happens, in code, in this order:

1. The entry: `vault.Vault().get(site)`, or `entry_for_url(page URL)` (the most specific domain).
2. The domain check (`url_problem`): the page's real URL (after redirects) must be on one of the entry's domains or a
   subdomain of one, by scout/sitematch.py's rule (never a registrable-domain guess); over https, or plain http only
   on a loopback host (`PLAIN_HTTP_OK`: a loopback address, `localhost`, a name under `.localhost`). Every step checks
   it again, and also every frame whose fields are used and the URL the form submits to. Refused: the Q8 gate
   `sign-in-domain`; nothing is typed.
3. The site profile (the agent, `Scout._sign_in_profile`): the browser moves to the entry's site profile so the
   sign-in persists; none for the site: one is made from the profile of the task's route. Never across the Tor choice.
4. The fields (FIELD_RULES, one ordered table), the submit control (SUBMIT_RULES), steps (user name, then Next, then
   password; a one-time-code step) up to STEP_LIMIT. A CAPTCHA or bot check ends in a hand-off. A one-time code comes
   from the entry's seed (`vault.otp_now`); no seed: a hand-off ("enter the code sent to you").
5. Each submit goes through the approval gate as an `Action(kind="sign-in")`: the payment and identity classes come
   first (a sign-in on a payment page still asks the person); an ordinary sign-in needs no approval in any mode.
6. The outcome (OUTCOME_RULES): signed in, or a failure with its reason. A failure ends: a second `sign_in` for the
   same site in the task is refused (ATTEMPT_LIMIT) and the failure is a Q8 hint (`sign-in-failed`).

The secret never leaves the vault and the page. Values are filled by Playwright's `fill` on the located element:
through no agent tool, into no log. The page JS here reads attributes and label texts, never a field's value. A
filled field is marked `data-scout-secret`, so a page snapshot never reads it, and every screenshot masks it (with
every password and one-time-code field: `agent_tools.secret_masks`). Errors carry a fixed text, never an exception's.
The model gets `{signed_in: true}` or `{signed_in: false, reason, next}`; the record keeps the site, the outcome and
the reason.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlsplit

from . import sitematch
from .approvals import Action, normalise, page_action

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
    form_actions: dict[tuple[int, int], str | None] = field(default_factory=dict)
    foreign_password: bool = False           # a password field in a frame that failed the domain check
    text: str = ""

    def passwords(self) -> list[Field]:
        return [f for f in self.fields if f.type == "password"]


# -- the field-finding rules ---------------------------------------------------------------------------------------
# Each rule: a role, what it recognises, and a test of one Field. For a role, the first rule that matches any field
# decides; later rules are tried only when no field matched the earlier ones. Words are read over normalised names
# (labels, name, id, placeholder, aria-label, title): camelCase split, `_ - / .` as spaces, accents folded.

TEXT_TYPES = ("text", "email", "tel", "number", "")
USER_WORDS = re.compile(r"(?<!\w)(user\w*|e ?mail\w*|login|log in|sign in|account\w*|benutzer\w*|identifiant|"
                        r"usuario|utente|χρηστ\w*)(?!\w)")
OTP_WORDS = re.compile(r"(?<!\w)(otp|totp|2fa|mfa|one time|verification|authenticat\w*|security code|code|"
                       r"token|bestatigungscode|codigo|κωδικ\w*)(?!\w)")


def _tokens(f: Field) -> set[str]:
    return set(f.autocomplete.split())


@dataclass(frozen=True)
class FieldRule:
    role: str                           # username | password | otp
    recognises: str
    test: Callable[[Field], bool]
    after_secret_only: bool = False     # only once a password or code was submitted in this sign-in


FIELD_RULES: tuple[FieldRule, ...] = (
    FieldRule("password", "type=password (not a new password)",
              lambda f: f.type == "password" and "new-password" not in _tokens(f)),
    FieldRule("otp", "autocomplete=one-time-code", lambda f: "one-time-code" in _tokens(f) and f.type != "password"),
    FieldRule("otp", "names such as otp, code, 2fa, verification",
              lambda f: f.type in TEXT_TYPES and bool(OTP_WORDS.search(f.text)), after_secret_only=True),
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
        hit = [f for f in fields if f.k not in taken and rule.test(f)]
        if hit:
            return hit
    return []


@dataclass
class Picked:
    username: Field | None = None
    password: Field | None = None
    otp: Field | None = None
    problem: str | None = None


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
        if any(every[f.form] > 1 for f in pws if f.form[1] >= 0):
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

ERROR_WORDS = re.compile(r"(?<!\w)(incorrect|invalid|wrong|not recogni[sz]ed|does ?n[o']?t match|do ?n[o']?t match|"
                         r"try again|failed|unknown (user|account|email)|no account|could ?n[o']?t sign|unable to sign|"
                         r"falsch|ungultig|fehlgeschlagen|incorrecto|incorrecta|invalido|errato|errata|"
                         r"λαθος|λανθασμεν\w*)(?!\w)")


@dataclass(frozen=True)
class Facts:
    """What the page shows after the last submit."""
    secret_sent: bool           # a password or a one-time code was submitted in this sign-in
    password_field: bool        # a password field is still (or again) on the page
    error_text: bool            # error words appeared that were not on the page before the submit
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
    OutcomeRule(True, "the password field is gone and no error shows",
                lambda f: not f.password_field and not f.error_text),
    OutcomeRule(True, "the page moved to another path on the same site, with no password field",
                lambda f: f.path_changed and f.same_site and not f.password_field),
)
UNCLEAR = "could not confirm the sign-in"


def outcome(facts: Facts) -> tuple[bool, str]:
    """The first rule of OUTCOME_RULES that matches; none: a failure, UNCLEAR."""
    for rule in OUTCOME_RULES:
        if rule.test(facts):
            return rule.signed_in, rule.reason
    return False, UNCLEAR


def new_errors(before: str, after: str) -> bool:
    """Error words on the page after the submit that were not there before it."""
    was = {m.group(0) for m in ERROR_WORDS.finditer(normalise(before))}
    return any(m.group(0) not in was for m in ERROR_WORDS.finditer(normalise(after)))


# -- the attempt limit ---------------------------------------------------------------------------------------------

def failures(state: dict, site: str) -> list[dict]:
    """The sign-ins to `site` in this task that were tried and failed."""
    return [s for s in state.get("sign_ins", []) if s.get("site") == site and s.get("outcome") == "failed"]


def limit_reached(state: dict, site: str) -> dict | None:
    """The first failed attempt when ATTEMPT_LIMIT is reached (the next sign-in is refused), else None."""
    done = failures(state, site)
    return done[0] if len(done) >= ATTEMPT_LIMIT else None


# -- the page JS ---------------------------------------------------------------------------------------------------
# Runs in one frame. Tags each visible field and button with data-scout-cand, returns their attributes and label
# texts (FORM_JS's helpers: never a field's value; a button's own caption is its name), where each form submits (the
# action attribute, resolved), the strings of the frames (src and title) and CAPTCHA widgets, and the page's text.

def _survey_js() -> str:
    from .browser.agent_tools import FORM_JS
    return "() => {" + FORM_JS + r"""
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none';
  };
  const forms = [...document.querySelectorAll('form')];
  const fIdx = (el) => { const f = _formOf(el); return f ? forms.indexOf(f) : -1; };
  const D = document.documentElement;
  let next = Number(_attr(D, 'data-scout-cand-next') || '1');
  const tag = (el) => {
    let k = _attr(el, 'data-scout-cand');
    if (!k) { k = 's' + next++; Element.prototype.setAttribute.call(el, 'data-scout-cand', k); }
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
                 form: fIdx(el)});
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
  D.setAttribute('data-scout-cand-next', String(next));
  const formActions = forms.map(f => resolve(_has(f, 'action') ? _attr(f, 'action') : null));
  const frames = [...document.querySelectorAll('iframe, frame')].map(f => (_attr(f, 'src') || '') + ' ' + (_attr(f, 'title') || ''));
  let widgets = 0;
  try {
    widgets = document.querySelectorAll('.g-recaptcha, .h-captcha, .cf-turnstile, [data-sitekey], [id*=captcha i], ' +
                                        '[class*=captcha i], [name*=captcha i]').length;
  } catch (e) { widgets = 0; }
  return {fields, buttons, formActions, frames, widgets, title: document.title || '',
          text: _text(document.body ? document.body.innerText : '').slice(0, 6000)};
}
"""


SURVEY_JS = _survey_js()


def captcha_seen(raw_text: str, title: str, frame_strings: list[str], widgets: int) -> bool:
    """A CAPTCHA or bot check (the detection the vision tools and the search engines use): a widget, a frame that
    names one, or challenge wording on the page."""
    from .tools.search import BLOCK_TEXT
    from .vision import CAPTCHA_WORDS
    return (widgets > 0 or any(CAPTCHA_WORDS.search(s) for s in frame_strings if s.strip())
            or bool(BLOCK_TEXT.search(raw_text)) or bool(re.search(r"captcha|are you a robot", title, re.I)))


async def survey(page: Any, domains: tuple[str, ...], *, after_secret: bool = False) -> Survey:
    """The page as sign_in sees it. The main frame's URL must pass the domain check; another frame's fields count only
    when its own URL passes it too; a form whose target (or a button whose formaction) fails it is a problem."""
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
            raw = await fr.evaluate(SURVEY_JS)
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
        for f in raw.get("fields") or []:
            out.fields.append(Field(k=str(f["k"]), type=str(f.get("type") or "text"),
                                    autocomplete=str(f.get("autocomplete") or ""),
                                    names=tuple(str(n) for n in f.get("names") or ()), form=(i, int(f.get("form", -1))),
                                    frame=fr))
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


def refused(reason: str, next_: str = NEXT_HAND_OFF, gate: str | None = None) -> Result:
    return Result(False, "refused", reason, next_, gate=gate)


class Stop(Exception):
    """Ends a sign-in with a Result (never an exception's text)."""

    def __init__(self, result: Result):
        super().__init__(result.reason)
        self.result = result


class SignIn:
    """One sign-in on the browser's current page with one vault entry. Runs the browser steps on the runner's loop
    and the approval gate (`approve`, the agent's `_gate`) on the caller's thread."""

    def __init__(self, runner: Any, entry: Any, approve: Callable[[Action], bool], *,
                 otp: Callable[[Any], str] | None = None):
        from . import vault
        self.r, self.entry, self.approve = runner, entry, approve
        self.otp = otp or vault.otp_now
        self.domains = tuple(entry.domains)
        self.secret_sent = False
        self.submitted = False

    # browser pieces (on the runner's loop)
    def _survey(self) -> Survey:
        async def go():
            page = await self.r._ensure()
            return await survey(page, self.domains, after_secret=self.secret_sent)
        return self.r.run(go(), timeout=60)

    def _fill(self, f: Field, value: str, what: str) -> None:
        async def go():
            loc = f.frame.locator(f'[data-scout-cand="{f.k}"]').first
            await loc.evaluate("el => Element.prototype.setAttribute.call(el, 'data-scout-secret', '1')")
            await loc.fill(value, timeout=FILL_TIMEOUT_MS)
        try:
            self.r.run(go(), timeout=30)
        except Exception:  # noqa: BLE001 - never an exception's text: it could quote what was typed
            raise Stop(refused(f"could not fill the {what} field", NEXT_HAND_OFF)) from None

    def _clear(self, fields: list[Field]) -> None:
        async def go():
            for f in fields:
                try:
                    await f.frame.locator(f'[data-scout-cand="{f.k}"]').first.fill("", timeout=FILL_TIMEOUT_MS)
                except Exception:  # noqa: BLE001 - best effort: the page is left as it is
                    pass
        try:
            self.r.run(go(), timeout=30)
        except Exception:  # noqa: BLE001
            pass

    def _facts(self, target: Field | Button) -> dict:
        from .browser.agent_tools import FORM_FACTS_JS, with_frames

        async def go():
            page = await self.r._ensure()
            try:
                facts = await target.frame.locator(f'[data-scout-cand="{target.k}"]').first.evaluate(FORM_FACTS_JS)
            except Exception:  # noqa: BLE001 - unknown facts only make the gate stricter
                facts = {}
            return with_frames(facts or {}, page)
        try:
            return self.r.run(go(), timeout=30)
        except Exception:  # noqa: BLE001
            return {}

    def _press(self, button: Button | None, anchor: Field) -> None:
        async def go():
            page = await self.r._ensure()
            if button is not None:
                await button.frame.locator(f'[data-scout-cand="{button.k}"]').first.click(timeout=LOAD_TIMEOUT_MS)
            else:
                await anchor.frame.locator(f'[data-scout-cand="{anchor.k}"]').first.press("Enter",
                                                                                       timeout=LOAD_TIMEOUT_MS)
            for state in ("domcontentloaded", "load"):
                try:
                    await page.wait_for_load_state(state, timeout=LOAD_TIMEOUT_MS)
                except Exception:  # noqa: BLE001 - a page that keeps loading is read as it is
                    pass
            await asyncio.sleep(SETTLE_SECONDS)
        try:
            self.r.run(go(), timeout=60)
        except Exception:  # noqa: BLE001
            raise Stop(refused("could not submit the sign-in form", NEXT_HAND_OFF)) from None

    # the steps
    def _gate(self, s: Survey, anchor: Field, button: Button | None, filled: list[Field]) -> None:
        """The submit's own checks: where the form submits passes the domain check, and the approval gate approves
        it as a sign-in (a payment or identity page still goes to the person)."""
        target = button.action if button is not None else s.form_actions.get(anchor.form)
        if target is not None and url_problem(target, self.domains):
            raise Stop(refused(f"the sign-in form submits to another place: {url_problem(target, self.domains)}",
                               gate="sign-in-domain"))
        facts = self._facts(button or anchor)
        names = tuple(dict.fromkeys(n for n in ((*button.names,) if button else ()) + tuple(facts.get("names") or ())
                                    if n))
        from .browser.agent_tools import form_facts
        caption = button.names[0] if button is not None and button.names else "Enter"
        action = Action(summary=f'Sign in to {self.entry.site} ("{caption}") on {s.url}', url=s.url, names=names,
                        form=form_facts(facts.get("form")), kind="sign-in")
        action = page_action(action, facts.get("page"))
        if not self.approve(action):
            raise Stop(refused("the approval gate did not approve the sign-in's submit (a payment or identity page "
                               "goes to the person)", "hand_to_human, or ask the person to approve it when asked"))

    def _handoff(self, s: Survey, reason: str, steps: list[str]) -> Stop:
        return Stop(Result(False, "handed-off", reason, "a person takes over (the task waits for them)",
                           submitted=self.submitted,
                           handoff={"reason": reason, "url": s.url, "steps": steps}))

    def _captcha(self, s: Survey) -> Stop:
        return self._handoff(s, f"Sign-in to {self.entry.site}: the page shows a CAPTCHA or bot check, which Scout "
                                "never solves. A person solves it and signs in.",
                             ["Open the URL in the live view or the browser window", "Solve the check",
                              "Sign in", "Resume the task"])

    def _step(self, s: Survey, p: Picked) -> str:
        """Fill and submit one step; returns what was sent (user | password | otp)."""
        if p.password is not None:
            fill = ([(p.username, self.entry.username, "user name")] if p.username is not None else []) + \
                   [(p.password, self.entry.password, "password")]
            sent = "password"
        elif p.otp is not None:
            if not self.entry.otp_seed:
                raise self._handoff(s, f"Sign-in to {self.entry.site}: the site asks for a one-time code, and the "
                                       "vault entry has no seed for one. Enter the code sent to you.",
                                    ["Open the URL in the live view or the browser window",
                                     "Enter the code sent to you (by app, text or mail)", "Submit it",
                                     "Resume the task"])
            fill = [(p.otp, None, "one-time code")]
            sent = "otp"
        else:
            fill = [(p.username, self.entry.username, "user name")]
            sent = "user"
        anchor = fill[-1][0]
        button, problem = submit_for(anchor, s.buttons, secret_step=sent != "user")
        if problem:
            raise Stop(refused(problem, "hand_to_human"))
        self._gate(s, anchor, button, [f for f, _, _ in fill])
        try:
            for f, value, what in fill:
                self._fill(f, value if value is not None else self.otp(self.entry), what)
        except Stop:
            self._clear([f for f, _, _ in fill])
            raise
        self.submitted = True
        self._press(button, anchor)
        if sent in ("password", "otp"):
            self.secret_sent = True
        return sent

    def run(self) -> Result:
        try:
            return self._run()
        except Stop as e:
            e.result.submitted = e.result.submitted or self.submitted
            return e.result
        except Exception:  # noqa: BLE001 - never an exception's text; a submitted attempt counts as failed
            if self.submitted:
                return Result(False, "failed", "the browser failed during the sign-in", NEXT_FAILED, submitted=True)
            return refused("the browser failed before anything was submitted", "browser_read, then sign_in again "
                           "or hand_to_human")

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
            if before is not None:
                errors = new_errors(before.text, s.text)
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
        same = url_problem(after.url, self.domains) is None
        facts = Facts(secret_sent=self.secret_sent, password_field=bool(after.passwords()), error_text=errors,
                      path_changed=urlsplit(after.url).path != urlsplit(before.url).path, same_site=same)
        ok, why = outcome(facts)
        if ok:
            return Result(True, "signed-in", why, submitted=True)
        return Result(False, "failed", why, NEXT_FAILED, submitted=self.submitted)
