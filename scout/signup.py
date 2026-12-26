"""V2 S5: `sign_up(site)`. Scout's own code makes one account on a site (any site but those the user excluded); the
model never sees the address, the password, the mailbox's credentials or the confirmation link.

    sign_up(site)      site: the domain (the browser's page must be on it, on its sign-up page)

What happens, in code, in this order (S3's parts are reused, not copied: scout/signin.py):

1. The checks before anything (`check`): `site` is a domain (scout/sitematch.py); neither it nor the page is one of
   SCOUT_SIGNUP_EXCLUDE or a subdomain of one (the user's exceptions, empty by default: every other site is allowed,
   the user's autonomy doctrine of 2026-12-22; gate signup-excluded); the page is on the site
   (`signin.url_problem`: https, plain http only on a loopback host; gate signup-domain). One account per site
   (`same_site`: two domains are one site when one is the other or a subdomain of it, or when they share a
   registrable domain, scout/independence.py; broader than sitematch's rule, which keeps deciding where credentials
   go): a site with a vault entry is refused ("use sign_in"), so is a site with an entry in the register (below) of
   any outcome but a clean failure before a submit, and a second attempt in the same task. The mailbox
   (SCOUT_SIGNUP_MAILBOX, a key of PROVIDERS): `own` (IMAP) cannot go through `http_client`, so with the task's Tor
   choice on it is refused. Every refusal is a Q8 gate with its unlock text (scout/hints.py).
2. The site profile: the browser moves to the site's own profile, made from the task's route when there is none
   (S3's `Scout._sign_in_profile`; never across the Tor choice). The register entry is claimed (`Register.claim`,
   under its lock: two tasks cannot both sign up on one site).
3. The form (`plan`): S3's survey (the page, every frame and the form's target checked by domain; never a value
   read), the sign-up fields by SIGNUP_FIELD_RULES (e-mail, user name, password, password confirmation), the
   submit control by SUBMIT_RULES. A CAPTCHA, a required field Scout cannot fill truthfully (a name, a birth date, a
   phone, an address, a select, anything else), a terms box when SCOUT_SIGNUP_ACCEPT_TERMS is not yes, or a page
   that asks for payment details or an identity document (approvals.page_kinds): a structured hand-off (S6) before
   anything is typed. Scout never invents personal data.
4. The approval gate: the submit is an `Action(kind="sign-up")` (the S4 class `sign-up`: like irreversible).
5. The account: the mailbox makes an address (PROVIDERS, through `http_client(tor)`), the password is generated
   (`make_password`), each secret goes to the task's scrubber (scout/redact.py) and the request guard the moment it
   exists. Before the submit, the credentials go into the vault as an entry for the site marked `pending`, and the
   register says `pending` (submitted): a crash after the submit cannot lose them or register again.
6. Fill and submit with S3's checks at the moment of use (`SignIn._fill`, `_press`: the page, the frame, the
   element's document and the live form target; POST only; no new-tab target; requestSubmit, never Enter in a form).
7. The page after the submit (PAGE_RULES): a CAPTCHA, a rejected address, a limit or a ban, an existing account, an
   error, a code asked by mail: an outcome. Otherwise the confirmation message is awaited: polling the mailbox at
   POLL_SECONDS up to CONFIRM_SECONDS (a deadline, not a retry: rule 15 does not apply; HTTP errors are retried by
   the transport). Only a link on one of the site's domains that passes `signin.url_problem` (https, plain http
   only on a loopback host; `confirmation_link`) is opened, in the browser; no link is followed elsewhere. No
   message by the deadline: `unconfirmed`, with a hand-off naming the mailbox. A link that did not open, a server
   error, a code still asked for: `unconfirmed`; a 4xx answer, an error on the page: `failed`. Never `confirmed`
   when Scout is unsure.
8. The outcome (OUTCOMES), written to the register and the record: confirmed (the vault mark is cleared; sign_in
   follows if the site asks), rejected-address, captcha, needs-person, unconfirmed, failed. After a refusal by the
   site the vault entry stays, marked `failed`. A failure before the submit is clean: the entry and the mailbox go,
   and the register says so (a later sign-up may try again).

The register (`$SCOUT_HOME/signups.json`, beside the vault) holds one entry per site domain (as
`sitematch.normalize_domain` writes it) with its outcome and date. Scout never clears it; the user removes an entry
with `python -m scout signups remove <site>`. A register that cannot be read stops every sign-up (fail closed).
Every register entry of the same site (`same_site`) counts: any one that blocks, blocks.

The model gets `{signed_up: true}` or `{signed_up: false, reason, next}`, nothing more.
"""

from __future__ import annotations

import contextlib
import email
import email.policy
import fcntl
import html
import imaplib
import json
import os
import re
import secrets as _secrets
import ssl
import string
import time
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import parse_qsl, urlsplit

from . import input_guard, signin, sitematch
from .approvals import normalise, page_kinds
from .independence import registrable_domain
from .config import ROOT, scout_home

CONFIRM_SECONDS = 300         # how long Scout waits for the confirmation message (a deadline, not a retry)
POLL_SECONDS = 10             # how often the mailbox is read meanwhile
TOOL_SECONDS = CONFIRM_SECONDS + 240   # the tool's own time limit in the agent (above TOOL_SECONDS of the others)
ATTEMPT_LIMIT = 1             # sign-up attempts per site and task
PASSWORD_LENGTH = 24
REGISTER_FILE = "signups.json"
REGISTER_VERSION = 1
DEFAULT_PROVIDER = "mailtm"
SITE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")      # vault.SITE_RE

SIGN_UP_TOOL = {"type": "function", "function": {
    "name": "sign_up",
    "description": "Make an account on a site, on its sign-up page open in the browser (any site but those the user "
                   "excluded for sign-ups). "
                   "Scout's own code makes a mailbox, fills the form with a generated password, submits it and "
                   "follows the confirmation link from the mail; you never see the address, the password or the "
                   "link. One account per site: never for a site Scout has an account on (use sign_in). Returns "
                   "signed_up true (then sign_in if the site asks you to sign in), or false with the reason and "
                   "what to do next.",
    "parameters": {"type": "object", "properties": {
        "site": {"type": "string", "description": "The site's domain, e.g. example.org (the page must be on it)."}},
        "required": ["site"]}}}


class SignUpError(RuntimeError):
    """A setting, the register or a mailbox: the cause and the fix. Never carries a secret."""


class MailboxError(SignUpError):
    """A mailbox provider failed: the cause and the fix."""


# -- settings -----------------------------------------------------------------------------------------------------

def _env(name: str) -> str:
    if not os.environ.get("PYTEST_CURRENT_TEST"):     # never under pytest: a developer's .env must not reach a test
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env", override=False)
    return os.environ.get(name, "")


def excluded_domains() -> tuple[str, ...]:
    """SCOUT_SIGNUP_EXCLUDE, each normalised (sitematch); empty by default (every site is allowed). A value that is
    no domain is an error naming it and the fix (never skipped: a typo must not open the site it meant to close)."""
    out = []
    for raw in _env("SCOUT_SIGNUP_EXCLUDE").split(","):
        if not raw.strip():
            continue
        try:
            out.append(sitematch.normalize_domain(raw))
        except sitematch.SiteError as e:
            raise SignUpError(f"SCOUT_SIGNUP_EXCLUDE: {raw.strip()[:80]!r} cannot be used ({e}). Fix: list the "
                              "sites Scout must not sign up on as domains, comma-separated, e.g. "
                              "SCOUT_SIGNUP_EXCLUDE=bank.example,mail.example.org (each one's subdomains are "
                              "excluded too)") from None
    return tuple(dict.fromkeys(out))


def excluded_by(domain: str, url: str | None, excluded: tuple[str, ...] | list[str]) -> str | None:
    """The excluded domain that the site or the page's URL is, or is a subdomain of; None when neither is."""
    host = sitematch.host_of(url) if url else None
    return next((x for x in excluded if sitematch.host_matches(domain, x) or sitematch.host_matches(host, x)), None)


def retired_domains_note() -> str | None:
    """SCOUT_SIGNUP_DOMAINS is retired (2026-12-22): a note for `run` and `resume` when it is still set."""
    if _env("SCOUT_SIGNUP_DOMAINS").strip():
        return ("note: SCOUT_SIGNUP_DOMAINS no longer has any effect: sign_up may sign up on every site except the "
                "ones in SCOUT_SIGNUP_EXCLUDE.")
    return None


def same_site(a: str, b: str) -> bool:
    """For the one-account-per-site rule only: two domains are one site when one is the other or a subdomain of it
    (sitematch.overlap), or when they share a non-empty registrable domain (www.shop.example and
    accounts.shop.example). Broader than sitematch's rule, which is the safe direction here (it only refuses more);
    credentials and URLs keep sitematch's exact rule."""
    if not a or not b:
        return False
    if sitematch.overlap(a, b):
        return True
    ra, rb = registrable_domain(a), registrable_domain(b)
    return bool(ra) and ra == rb


def same_site_url(url: str | None, domain: str) -> bool:
    """The page at `url` is on `domain`'s site (same_site with the URL's host)."""
    host = sitematch.host_of(url) if url else None
    return bool(host) and same_site(host, domain)


def mailbox_choice() -> str:
    """SCOUT_SIGNUP_MAILBOX: a key of PROVIDERS (default mailtm)."""
    raw = _env("SCOUT_SIGNUP_MAILBOX").strip().lower() or DEFAULT_PROVIDER
    if raw not in PROVIDERS:
        raise SignUpError(f"SCOUT_SIGNUP_MAILBOX is {raw[:40]!r}, which Scout does not know. Fix: set it to "
                          + " or ".join(PROVIDERS) + f" (empty: {DEFAULT_PROVIDER})")
    return raw


def terms_allowed() -> bool:
    """SCOUT_SIGNUP_ACCEPT_TERMS=yes: Scout may tick a sign-up form's terms box. Empty or no: it hands off."""
    raw = _env("SCOUT_SIGNUP_ACCEPT_TERMS").strip().lower()
    if raw in ("", "no"):
        return False
    if raw == "yes":
        return True
    raise SignUpError(f"SCOUT_SIGNUP_ACCEPT_TERMS is {raw[:20]!r}. Fix: set it to yes or no (empty: no)")


# -- generated values ---------------------------------------------------------------------------------------------

SYMBOLS = "-_.!@#%+="


def make_password(length: int = PASSWORD_LENGTH) -> str:
    """A long random password with lower and upper case letters, digits and symbols (one of each at least)."""
    rng = _secrets.SystemRandom()
    groups = (string.ascii_lowercase, string.ascii_uppercase, string.digits, SYMBOLS)
    chars = [rng.choice(g) for g in groups] + [rng.choice("".join(groups)) for _ in range(max(length, 12) - 4)]
    rng.shuffle(chars)
    return "".join(chars)


def make_name(length: int = 12) -> str:
    """A random user name (letters and at least one digit): no personal data."""
    rng = _secrets.SystemRandom()
    alpha = string.ascii_lowercase + string.digits
    body = [rng.choice(string.ascii_lowercase)] + [rng.choice(alpha) for _ in range(length - 2)] + \
           [rng.choice(string.digits)]
    return "".join(body)


TOKEN_MIN = 12
WORDISH = re.compile(r"[A-Z]?[a-z]+|[A-Z]+")            # one word: lower case, capitalised or upper case


def token_like(part: str) -> bool:
    """A part of a link that looks like a token, not a word: at least TOKEN_MIN characters from the URL-safe,
    base64 and hex alphabets, with a digit or with mixed case inside a piece; never plain words, lower case or
    joined by - _ . (email-confirmation, Confirm-Account)."""
    if len(part) < TOKEN_MIN or not re.fullmatch(r"[A-Za-z0-9_.~+/=%-]+", part):
        return False
    if re.search(r"\d", part):
        return True
    pieces = [x for x in re.split(r"[-_.~]+", part) if x]
    return not all(WORDISH.fullmatch(x) for x in pieces)


def secret_parts(url: str) -> list[str]:
    """The parts of a confirmation link that may be its token (scrubbed wherever the page's URL is recorded, and
    watched by the request guard): query values, path segments and the fragment that are token_like."""
    parts = urlsplit(url)
    out = [v for _, v in parse_qsl(parts.query, keep_blank_values=False) if token_like(v)]
    out += [seg for seg in parts.path.split("/") if token_like(seg)]
    if parts.fragment and token_like(parts.fragment):
        out.append(parts.fragment)
    return out


# -- the register -------------------------------------------------------------------------------------------------

def register_path() -> Path:
    """$SCOUT_HOME/signups.json, beside the vault. Finding it creates nothing."""
    return scout_home(create=False) / REGISTER_FILE


def _day(at: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d", time.localtime(float(at)))
    except (TypeError, ValueError):
        return "an unknown date"


def clean_failure(e: dict) -> bool:
    """The only register entry that allows another sign-up: a failure before anything was submitted."""
    return e.get("outcome") == "failed" and e.get("submitted") is False


def blocks(domain: str, e: dict) -> str | None:
    """Why a register entry stops another sign-up on its site (None: it does not)."""
    if clean_failure(e):
        return None
    outcome, when = str(e.get("outcome") or "unknown"), _day(e.get("at"))
    task = f", task {e['task']}" if e.get("task") else ""
    if outcome == "pending":
        why = f"a sign-up on {domain} began on {when}{task} and did not finish (it may have made an account)"
    elif outcome == "rejected-address":
        why = f"{domain} rejected the address of the sign-up on {when}"
    elif outcome == "failed":
        why = f"the sign-up on {domain} on {when} was turned down by the site ({str(e.get('reason') or '')[:160]})"
    else:
        why = f"Scout already signed up on {domain} on {when} (outcome: {outcome}{task})"
    return why + "; Scout makes one account per site and never a second one"


class Register:
    """The sign-up register: one entry per site domain, with its outcome and date. Shared lock to read, exclusive
    to change; atomic 0600 writes. Unknown fields (a newer Scout's) are kept as they are."""

    def __init__(self, path: str | os.PathLike | None = None):
        self.path = Path(path) if path else register_path()
        self._top: dict = {}

    @contextlib.contextmanager
    def _locked(self, exclusive: bool) -> Iterator[None]:
        folder = self.path.parent
        if exclusive and not folder.exists():
            folder.mkdir(parents=True, mode=0o700)
            os.chmod(folder, 0o700)
        if not exclusive and not folder.exists():
            yield
            return
        fd = os.open(self.path.with_name(self.path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            yield
        finally:
            os.close(fd)

    def _read(self) -> dict[str, dict]:
        if not self.path.exists():
            self._top = {}
            return {}
        fix = (f"Fix: check {self.path}; restore it from a copy, or move it aside only if no account was made since "
               "it broke. Scout does not sign up while it cannot tell where it has accounts.")
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as e:
            raise SignUpError(f"the sign-up register {self.path} cannot be read ({type(e).__name__}). {fix}") from None
        sites = raw.get("sites") if isinstance(raw, dict) else None
        if not isinstance(sites, dict) or not all(isinstance(k, str) and isinstance(x, dict) for k, x in sites.items()):
            raise SignUpError(f"the sign-up register {self.path} is not in a shape Scout knows (a 'sites' table of "
                              f"entries). {fix}")
        self._top = {k: x for k, x in raw.items() if k not in ("sites", "version")}
        return {k: dict(x) for k, x in sites.items()}

    def _write(self, sites: dict[str, dict]) -> None:
        from .vault import _atomic_write
        data = {**self._top, "version": REGISTER_VERSION, "sites": dict(sorted(sites.items()))}
        _atomic_write(self.path, (json.dumps(data, indent=1, ensure_ascii=False) + "\n").encode())

    def entries(self) -> dict[str, dict]:
        with self._locked(exclusive=False):
            return self._read()

    @staticmethod
    def _matching(sites: dict[str, dict], site: str, url: str | None) -> list[tuple[str, dict]]:
        """Every entry of the same site as `site` or the page at `url` (same_site), most specific first."""
        hits = [(d, e) for d, e in sites.items() if same_site(d, site) or same_site_url(url, d)]
        return sorted(hits, key=lambda de: (de[0] != site, -len(de[0])))

    @classmethod
    def _blocking(cls, sites: dict[str, dict], site: str, url: str | None) -> str | None:
        """Why another sign-up on the site is refused: the first matching entry that blocks (any one blocks)."""
        return next((why for d, e in cls._matching(sites, site, url) if (why := blocks(d, e))), None)

    def matching(self, site: str, url: str | None = None) -> list[tuple[str, dict]]:
        """Every register entry of the same site as `site` (or the page at `url`), most specific first."""
        return self._matching(self.entries(), site, url)

    def find(self, site: str, url: str | None = None) -> tuple[str, dict] | None:
        """The entry for `site` itself when there is one, else the most specific entry of the same site."""
        hits = self.matching(site, url)
        return hits[0] if hits else None

    def blocking(self, site: str, url: str | None = None) -> str | None:
        """Why the register refuses a sign-up on `site` (any entry of the same site that blocks), or None."""
        return self._blocking(self.entries(), site, url)

    def claim(self, site: str, *, task: str, entry: str, url: str | None = None) -> str | None:
        """Under the exclusive lock: None, and the site's entry says `pending` (not submitted); or why another
        sign-up is refused (checked again here: two tasks cannot both pass). Any entry of the same site that blocks
        refuses it; the others (clean failures) are removed before the new entry is written."""
        with self._locked(exclusive=True):
            sites = self._read()
            why = self._blocking(sites, site, url)
            if why:
                return why
            for d, _ in self._matching(sites, site, url):
                sites.pop(d, None)
            sites[site] = {"outcome": "pending", "submitted": False, "at": round(time.time(), 3), "task": task,
                           "entry": entry}
            self._write(sites)
            return None

    def finish(self, site: str, outcome: str, *, submitted: bool, reason: str = "", task: str | None = None,
               entry: str | None = None) -> None:
        """Write the site's outcome (and whether anything was submitted), keeping its other fields."""
        with self._locked(exclusive=True):
            sites = self._read()
            e = sites.get(site, {})
            e.update({"outcome": outcome, "submitted": bool(submitted), "at": round(time.time(), 3),
                      "reason": str(reason)[:300]})
            if task:
                e["task"] = task
            if entry is not None:
                e["entry"] = entry
            elif not submitted:
                e.pop("entry", None)
            sites[site] = e
            self._write(sites)

    def remove(self, site: str) -> list[str]:
        """`scout signups remove`: the entries whose domain is `site` (normalised) or whose vault entry is named
        `site`. Returns the domains removed."""
        try:
            key = sitematch.normalize_domain(site)
        except sitematch.SiteError:
            key = None
        if not self.path.exists():
            return []
        with self._locked(exclusive=True):
            sites = self._read()
            gone = [d for d, e in sites.items() if d == key or e.get("entry") == site]
            for d in gone:
                del sites[d]
            if gone:
                self._write(sites)
            return gone


# -- the mailbox --------------------------------------------------------------------------------------------------

@dataclass
class Mailbox:
    """One address and what reading it needs. `repr` hides everything but the provider."""
    provider: str
    address: str
    password: str = ""
    token: str = ""
    id: str = ""
    entry: str = ""             # own: the vault entry of the user's mailbox (its password stays there)
    since: str = ""             # own: the last message id before the sign-up (later ones are new)

    def __repr__(self) -> str:
        return f"Mailbox({self.provider!r}, <hidden>)"

    __str__ = __repr__

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v}

    @classmethod
    def from_dict(cls, d: dict) -> "Mailbox":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: str(v) for k, v in d.items() if k in known and v is not None})


@dataclass
class Message:
    id: str
    subject: str = ""
    sender: str = ""
    text: str = ""
    html: str = ""


Remember = Callable[[str, str], None]     # (value, kind: username | password): the scrubber and the request guard


@dataclass
class ProviderContext:
    tor: bool
    remember: Remember
    store: Any = None                     # the vault (own: the user's mailbox entry)


class Provider:
    """A mailbox provider: create an address, wait for a message, read a message (and discard an address that
    was never used). A new provider is one class and one entry in PROVIDERS. `client` is an `http_client(tor)`
    client (a provider that cannot use one, like IMAP, is `tor_ok=False` in its entry and never runs with Tor)."""
    name = "?"

    def __init__(self, ctx: ProviderContext):
        self.ctx = ctx

    def create(self, client: Any) -> Mailbox:
        raise NotImplementedError

    def list_ids(self, client: Any, box: Mailbox) -> list[str]:
        """The ids of the messages in the mailbox, oldest first."""
        raise NotImplementedError

    def read(self, client: Any, box: Mailbox, mid: str) -> Message:
        raise NotImplementedError

    def discard(self, client: Any, box: Mailbox) -> None:
        """Remove an address nothing was sent with (best effort)."""

    def wait(self, client: Any, box: Mailbox, *, seen: set[str], deadline: float, interval: float = POLL_SECONDS,
             clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> Iterator[str]:
        """The ids of new messages as they arrive, polling every `interval` seconds until `deadline` (on `clock`).
        This is waiting for mail, not retrying a failed call (rule 15): a call that fails raises MailboxError."""
        while True:
            for mid in self.list_ids(client, box):
                if mid not in seen:
                    seen.add(mid)
                    yield mid
            left = deadline - clock()
            if left <= 0:
                return
            sleep(min(interval, left))


MAILTM_BASE = "https://api.mail.tm"
MAILTM_FIX = ("Fix: run `python scripts/mailbox_check.py` to see which layer fails; meanwhile set "
              "SCOUT_SIGNUP_MAILBOX=own (your own mailbox, Tor off) or hand the sign-up to a person.")


class _Unauthorized(Exception):
    pass


class MailTm(Provider):
    """mail.tm's HTTP API (https://docs.mail.tm), through `http_client(tor)`: GET /domains, POST /accounts, POST
    /token, GET /messages, GET /messages/{id}, DELETE /accounts/{id}. Lists are JSON-LD (`hydra:member`); a plain
    list or `member` is read too. An answer in another shape is an error with the cause, never a guess."""
    name = "mailtm"

    def __init__(self, ctx: ProviderContext, base: str = MAILTM_BASE):
        super().__init__(ctx)
        self.base = base.rstrip("/")

    def _req(self, client: Any, method: str, path: str, *, body: dict | None = None, token: str = "",
             want: tuple[int, ...] = (200, 201)) -> Any:
        import httpx
        headers = {"Accept": "application/ld+json, application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            r = client.request(method, self.base + path, json=body, headers=headers)
        except httpx.HTTPError as e:
            raise MailboxError(f"mail.tm could not be reached for {method} {path.split('?')[0]} ({type(e).__name__}): "
                               f"it may be down or blocked from here. {MAILTM_FIX}") from None
        if r.status_code == 401 and token:
            raise _Unauthorized()
        if r.status_code not in want:
            what = {429: "too many requests (the provider limits how often it may be asked)",
                    404: "not found (the API may have moved)", 422: "the provider refused the request"}.get(
                        r.status_code, "an unexpected status")
            raise MailboxError(f"mail.tm answered {r.status_code} to {method} {path.split('?')[0]}: {what}. "
                               f"{MAILTM_FIX}")
        if r.status_code == 204 or not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            raise MailboxError(f"mail.tm answered {method} {path.split('?')[0]} with something that is not JSON: its "
                               f"API may have changed. {MAILTM_FIX}") from None

    def _shape(self, path: str, what: str) -> MailboxError:
        return MailboxError(f"mail.tm answered {path} in a shape Scout does not know ({what}): its API may have "
                            f"changed. {MAILTM_FIX}")

    def _members(self, data: Any, path: str) -> list:
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("hydra:member", "member"):
                if isinstance(data.get(key), list):
                    return data[key]
        raise self._shape(path, "no list of items")

    def _token(self, client: Any, box: Mailbox) -> str:
        t = self._req(client, "POST", "/token", body={"address": box.address, "password": box.password})
        token = t.get("token") if isinstance(t, dict) else None
        if not isinstance(token, str) or not token:
            raise self._shape("/token", "no token")
        self.ctx.remember(token, "password")
        return token

    def _authed(self, client: Any, box: Mailbox, path: str, method: str = "GET",
                want: tuple[int, ...] = (200, 201)) -> Any:
        """A call with the mailbox's token; a token turned down (401) is renewed once with the mailbox's password."""
        try:
            return self._req(client, method, path, token=box.token, want=want)
        except _Unauthorized:
            box.token = self._token(client, box)
        try:
            return self._req(client, method, path, token=box.token, want=want)
        except _Unauthorized:
            raise MailboxError(f"mail.tm turned down the mailbox's token twice (401) for {path.split('?')[0]}. "
                               f"{MAILTM_FIX}") from None

    def create(self, client: Any) -> Mailbox:
        doms = [d for d in self._members(self._req(client, "GET", "/domains?page=1"), "/domains")
                if isinstance(d, dict) and isinstance(d.get("domain"), str) and d.get("isActive", True) is not False
                and not d.get("isPrivate")]
        if not doms:
            raise MailboxError(f"mail.tm lists no active public domain for new addresses. {MAILTM_FIX}")
        domain = doms[0]["domain"].strip().lower()
        if not re.fullmatch(r"[a-z0-9.-]{1,200}\.[a-z0-9-]{2,63}", domain):
            raise self._shape("/domains", "a domain that is not a host name")
        rng = _secrets.SystemRandom()
        local = rng.choice(string.ascii_lowercase) + "".join(rng.choice(string.ascii_lowercase + string.digits)
                                                             for _ in range(15))
        box = Mailbox(self.name, address=f"{local}@{domain}", password=make_password())
        self.ctx.remember(box.address, "username")       # known to the scrubber before anything is sent
        self.ctx.remember(box.password, "password")
        acct = self._req(client, "POST", "/accounts", body={"address": box.address, "password": box.password})
        if not isinstance(acct, dict) or not acct.get("id"):
            raise self._shape("/accounts", "no account id")
        box.id = str(acct["id"])
        box.token = self._token(client, box)
        return box

    def list_ids(self, client: Any, box: Mailbox) -> list[str]:
        items = self._members(self._authed(client, box, "/messages?page=1"), "/messages")
        if any(not isinstance(m, dict) or not m.get("id") for m in items):
            raise self._shape("/messages", "a message without an id")    # never a message silently skipped
        ids = [str(m["id"]) for m in items]
        return list(reversed(ids))                       # the API lists the newest first

    def read(self, client: Any, box: Mailbox, mid: str) -> Message:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", mid):
            raise self._shape("/messages", "a message id Scout does not use in a path")
        d = self._authed(client, box, f"/messages/{mid}")
        if not isinstance(d, dict):
            raise self._shape("/messages/{id}", "no message object")
        body = d.get("html")
        page = "\n".join(x for x in body if isinstance(x, str)) if isinstance(body, list) else \
            (body if isinstance(body, str) else "")
        sender = d.get("from") if isinstance(d.get("from"), dict) else {}
        text = d.get("text") if isinstance(d.get("text"), str) else ""
        subject = d.get("subject") if isinstance(d.get("subject"), str) else ""
        if not (text or page or subject):
            raise self._shape("/messages/{id}", "a message with no text, html or subject")
        return Message(id=mid, subject=subject, sender=str(sender.get("address") or ""), text=text, html=page)

    def discard(self, client: Any, box: Mailbox) -> None:
        if box.id and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", box.id):
            self._authed(client, box, f"/accounts/{box.id}", method="DELETE", want=(200, 204))


OWN_FIX = ("Fix: mark your own mailbox in the vault (python -m scout vault add MAIL --domain mail.example.org "
           "--user you@example.org --mailbox-imap imap.example.org), or set SCOUT_SIGNUP_MAILBOX=mailtm.")


class OwnMailbox(Provider):
    """The user's own mailbox: the vault entry marked as the mailbox (`vault add --mailbox-imap host[:port]`),
    read over IMAP with TLS (the standard library), INBOX read-only. IMAP cannot go through `http_client`, so it
    is never used with Tor on (its PROVIDERS entry says tor_ok=False)."""
    name = "own"
    imap_factory: Callable[..., Any] = imaplib.IMAP4_SSL
    exists: int | None = None             # the message count the last SELECT reported (None: not said)

    def __init__(self, ctx: ProviderContext):
        super().__init__(ctx)
        if ctx.tor:                                       # never reached through provider_for; a second lock
            raise MailboxError("the own mailbox is read over IMAP, which cannot go through Tor")
        from . import vault
        try:
            self.entry = (ctx.store or vault.Vault()).mailbox()
        except (vault.VaultError, OSError) as e:
            raise MailboxError(f"the vault could not be read for the mailbox: {str(e)[:300]}") from None
        if self.entry is None:
            raise MailboxError(f"no vault entry is marked as your mailbox. {OWN_FIX}")
        ctx.remember(self.entry.username, "username")
        ctx.remember(self.entry.password, "password")
        ctx.remember(self.entry.mail.get("address", ""), "username")

    @contextlib.contextmanager
    def _imap(self) -> Iterator[Any]:
        host, _, port = str(self.entry.mail.get("imap")).partition(":")
        try:
            m = self.imap_factory(host, int(port or 993), ssl_context=ssl.create_default_context(), timeout=30)
        except (OSError, ssl.SSLError, imaplib.IMAP4.error, ValueError) as e:
            raise MailboxError(f"the mailbox server of {self.entry.site} could not be reached over IMAP with TLS "
                               f"({type(e).__name__}). Fix: check its --mailbox-imap host and port (993 by default) "
                               "and that the server is up.") from None
        try:
            try:
                m.login(self.entry.username, self.entry.password)
                typ, data = m.select("INBOX", readonly=True)
                if typ != "OK":
                    raise imaplib.IMAP4.error("select")
                raw = next((x for x in data or [] if x), None)        # the SELECT's EXISTS: how many messages
                count = raw.decode() if isinstance(raw, bytes) else str(raw or "")
                self.exists = int(count) if count.strip().isdigit() else None
            except (OSError, ssl.SSLError, imaplib.IMAP4.error) as e:
                raise MailboxError(f"the mailbox of {self.entry.site} could not be opened ({type(e).__name__}: the "
                                   "sign-in or INBOX was refused). Fix: check the vault entry's user name and "
                                   "password (an app password, if the provider asks for one).") from None
            yield m
        finally:
            with contextlib.suppress(Exception):
                m.logout()

    IMAP_FIX = ("Fix: check that the mailbox server is up and supports IMAP4rev1 UID commands, or set "
                "SCOUT_SIGNUP_MAILBOX=mailtm.")

    def _command(self, m: Any, what: str, *args: Any) -> tuple[Any, Any]:
        """One UID command; a server error or a dropped connection is a MailboxError with the cause and the fix."""
        try:
            return m.uid(what, *args)
        except (OSError, ssl.SSLError, imaplib.IMAP4.error, imaplib.IMAP4.abort) as e:
            raise MailboxError(f"the mailbox server of {self.entry.site} failed a UID {what} "
                               f"({type(e).__name__}). {self.IMAP_FIX}") from None

    def _uids(self, m: Any, query: str) -> list[int]:
        typ, data = self._command(m, "SEARCH", None, query)
        if typ != "OK":
            raise MailboxError(f"the mailbox server turned down a search (UID SEARCH). {self.IMAP_FIX}")
        out = []
        for chunk in data or []:
            for x in (chunk.decode() if isinstance(chunk, bytes) else str(chunk or "")).split():
                if x.isdigit():
                    out.append(int(x))
        return sorted(set(out))

    def _last_uid(self, m: Any) -> int:
        """The highest UID in INBOX now: UIDNEXT - 1 from the SELECT's answer; else 0 when the SELECT said the
        INBOX is empty (`UID SEARCH *` on an empty mailbox is an error on some servers); else `UID SEARCH *` (the
        last message), never a search of every message."""
        try:
            _, data = m.response("UIDNEXT")
        except Exception:  # noqa: BLE001 - a server or library without it: the search below
            data = None
        raw = next((x for x in data or [] if x), None)
        text = raw.decode() if isinstance(raw, bytes) else str(raw or "")
        if text.strip().isdigit() and int(text) > 0:
            return int(text) - 1
        if self.exists == 0:
            return 0
        return max(self._uids(m, "*"), default=0)

    def create(self, client: Any) -> Mailbox:
        with self._imap() as m:
            since = self._last_uid(m)
        address = self.entry.mail.get("address") or self.entry.username
        return Mailbox(self.name, address=address, entry=self.entry.site, since=str(since))

    def list_ids(self, client: Any, box: Mailbox) -> list[str]:
        since = int(box.since or 0)
        with self._imap() as m:
            return [str(u) for u in self._uids(m, f"UID {since + 1}:*") if u > since]

    def read(self, client: Any, box: Mailbox, mid: str) -> Message:
        if not mid.isdigit():
            raise MailboxError("the mailbox server gave a message id that is not a number")
        with self._imap() as m:
            typ, data = self._command(m, "FETCH", mid, "(BODY.PEEK[])")
        raw = next((part[1] for part in data or [] if isinstance(part, tuple) and len(part) > 1), None)
        if typ != "OK" or not isinstance(raw, (bytes, bytearray)):
            raise MailboxError(f"the mailbox server did not return the message (UID FETCH). {self.IMAP_FIX}")
        msg = email.message_from_bytes(bytes(raw), policy=email.policy.default)
        text, page = [], []
        for part in msg.walk():
            if part.get_content_maintype() != "text" or part.get_filename():
                continue
            try:
                body = part.get_content()
            except Exception:  # noqa: BLE001 - a part in an encoding Python cannot read is skipped
                continue
            (page if part.get_content_subtype() == "html" else text).append(str(body))
        return Message(id=mid, subject=str(msg.get("subject") or ""), sender=str(msg.get("from") or ""),
                       text="\n".join(text), html="\n".join(page))


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    make: Callable[[ProviderContext], Provider]
    tor_ok: bool              # False: it cannot go through http_client (and so through Tor): refused with Tor on
    describes: str


PROVIDERS: dict[str, ProviderSpec] = {
    "mailtm": ProviderSpec("mailtm", lambda ctx: MailTm(ctx), True,
                           "a temporary address from mail.tm's API, through http_client (Tor when the task's "
                           "choice is on)"),
    "own": ProviderSpec("own", lambda ctx: OwnMailbox(ctx), False,
                        "your own mailbox: the vault entry marked with --mailbox-imap, read over IMAP with TLS "
                        "(Tor off only)"),
}


class MailboxRefused(SignUpError):
    """The chosen mailbox cannot be used under the task's Tor choice (a gate, never a fallback)."""


def provider_for(name: str, *, tor: bool, remember: Remember, store: Any = None) -> Provider:
    """The one function that reads PROVIDERS. With Tor on, a provider that cannot go through http_client is
    refused (MailboxRefused): never used directly, never swapped for another."""
    spec = PROVIDERS.get(name)
    if spec is None:
        raise SignUpError(f"no mailbox provider named {name!r}; known: {', '.join(PROVIDERS)}")
    if tor and not spec.tor_ok:
        raise MailboxRefused(f"the mailbox {name!r} ({spec.describes}) cannot go through Tor, and this task's Tor "
                             "choice is on")
    return spec.make(ProviderContext(tor=tor, remember=remember, store=store))


# -- the confirmation link ----------------------------------------------------------------------------------------

class _Anchors(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "a":
            self._href = next((v for k, v in attrs if k == "href" and v), None)
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            self.links.append((self._href.strip(), " ".join("".join(self._text).split())))
            self._href = None


URL_RX = re.compile(r"https?://[^\s<>\"'()\[\]]+", re.I)
CONFIRM_WORDS = re.compile(r"(?<!\w)(confirm\w*|verif\w*|activat\w*|validat\w*|complete (your )?(registration|sign ?up)|"
                           r"bestatig\w*|aktivier\w*|confirmer|valider|confirmar|verificar|activar|"
                           r"επιβεβαι\w*)(?!\w)")
NOT_CONFIRM_WORDS = re.compile(r"(?<!\w)(unsubscribe\w*|opt ?out|not (you|me)|wasn ?t me|was not me|cancel\w*|"
                               r"delet\w*|remov\w*|report\w*|block\w*|privacy|terms|help|support|faq|preferences|"
                               r"settings|abuse|deactivat\w*|abmelden|desinscri\w*|darse de baja)(?!\w)")


def links_in(msg: Message) -> list[tuple[str, tuple[str, ...]]]:
    """Every link of a message, once each: (URL, every anchor text it has), in the order they first appear. From
    the HTML's anchors (the parser already decodes the href's character references: never decoded twice) and bare
    URLs in the text part (as written) and the HTML part (its references decoded once). A bare URL adds no text."""
    p = _Anchors()
    try:
        p.feed(msg.html or "")
        p.close()
    except Exception:  # noqa: BLE001 - a broken HTML part: its bare URLs still count
        pass
    texts: dict[str, list[str]] = {}
    for u, t in p.links:
        texts.setdefault(u, [])
        if t and t not in texts[u]:
            texts[u].append(t)
    bare = [u for u in URL_RX.findall(msg.text or "")] + [html.unescape(u) for u in URL_RX.findall(msg.html or "")]
    for u in bare:
        texts.setdefault(u.rstrip(".,;:!?"), [])
    return [(u, tuple(t)) for u, t in texts.items()]


def confirmation_link(msg: Message, domains: tuple[str, ...] | list[str],
                      excluded: tuple[str, ...] | list[str] = ()) -> str | None:
    """The message's confirmation link, or None. Only a link that passes signin.url_problem for the site's domains
    counts (http(s), the host is one of them or a subdomain, https, plain http only on a loopback host) and whose
    host is not one of `excluded` (SCOUT_SIGNUP_EXCLUDE) or a subdomain of one; links elsewhere are ignored. A link any of whose anchor texts, or whose address, says unsubscribe, not me, cancel,
    delete and the like is never chosen. Among the rest: one whose text or address says confirm, verify or
    activate; else, when exactly one site link is left and the message itself speaks of confirming, that one."""
    site = []
    for u, texts in links_in(msg):
        if signin.url_problem(u, tuple(domains)) is not None:
            continue
        host = sitematch.host_of(u)
        if any(sitematch.host_matches(host, x) for x in excluded):
            continue
        parts = urlsplit(u)
        where = normalise(f"{parts.path} {parts.query}")
        if NOT_CONFIRM_WORDS.search(where) or any(NOT_CONFIRM_WORDS.search(normalise(t)) for t in texts):
            continue
        site.append((u, normalise(" ".join((*texts, where)))))
    for u, words in site:
        if CONFIRM_WORDS.search(words):
            return u
    if len(site) == 1 and CONFIRM_WORDS.search(normalise(f"{msg.subject} {msg.text} {msg.html}")):
        return site[0][0]
    return None


# -- the form -----------------------------------------------------------------------------------------------------

TEXT_TYPES = signin.TEXT_TYPES
EMAIL_WORDS = re.compile(r"(?<!\w)(e ?mail\w*|mail address|correo( electronico)?|courriel|adresse mail|"
                         r"ηλεκτρονικ\w* ταχυδρομει\w*)(?!\w)")
USERNAME_WORDS = re.compile(r"(?<!\w)(user ?name|user id|login( name)?|screen ?name|nick ?name|handle|benutzername|"
                            r"nom d utilisateur|nombre de usuario|ονομα χρηστη)(?!\w)")
CONFIRM_FIELD_WORDS = re.compile(r"(?<!\w)(confirm\w*|repeat\w*|again|retype|re ?enter|verify|wiederhol\w*|"
                                 r"bestatig\w*|confirmer|repetir|επαναλ\w*)(?!\w)")
REQUIRED_WORDS = re.compile(r"(?<!\w)(required|mandatory|pflicht\w*|obligatoire|obligatorio|υποχρεωτικ\w*)(?!\w)")
TERMS_WORDS = re.compile(r"(?<!\w)(terms|conditions|terms of (service|use)|privacy|policy|policies|eula|tos|rules|"
                         r"agb|nutzungsbedingungen|datenschutz\w*|regeln|conditions generales|cgu|cgv|reglement|"
                         r"politique|terminos|condiciones|politica|normas|ορους|ορων|πολιτικ\w*)(?!\w)")
# Boxes that are no terms, whatever else they say: marketing, newsletters, age and residency. Scout never ticks one:
# a required one is a field it cannot fill truthfully (a hand-off), an optional one stays unticked.
NOT_TERMS_WORDS = re.compile(r"(?<!\w)(newsletter\w*|marketing|promotion\w*|promotional|offers?|deals|news|updates|"
                             r"advertis\w*|partners?|third part\w*|(e ?mails?|messages|sms|texts) (from|about)|"
                             r"years?( old)?|age|aged|older|adult|over \d+|\d+ or (older|over)|resident\w*|"
                             r"citizen\w*|live in|living in|reside\w*|werbung|angebote|alter|jahre|publicite|"
                             r"offres|ans|publicidad|ofertas|anos|edad|ενημερωτικ\w*|ηλικια)(?!\w)")


def is_terms(b: Any) -> bool:
    """A checkbox that accepts the site's terms: explicit terms, conditions, privacy, policy, EULA or rules wording
    (a bare agree or accept counts only with one of those), and nothing of NOT_TERMS_WORDS."""
    return b.kind == "checkbox" and bool(TERMS_WORDS.search(b.text)) and not NOT_TERMS_WORDS.search(b.text)


def _tokens(f: signin.Field) -> set[str]:
    return set(f.autocomplete.split())


@dataclass
class FormView:
    """The fields of the sign-up form (the form of its password field), for the field rules."""
    fields: list

    def password_index(self, f: signin.Field) -> int:
        pws = [g.k for g in self.fields if g.type == "password"]
        return pws.index(f.k) if f.k in pws else -1


@dataclass(frozen=True)
class SignUpFieldRule:
    role: str                   # email | username | password | confirm
    recognises: str
    test: Callable[[signin.Field, FormView], bool]


# One ordered table: for each field of the form, the first rule that matches decides its role. A field no rule
# matches is not Scout's to fill: when it is required, a person fills it (a hand-off), else it stays empty.
SIGNUP_FIELD_RULES: tuple[SignUpFieldRule, ...] = (
    SignUpFieldRule("confirm", "the form's second password field (the password again)",
                    lambda f, v: f.type == "password" and v.password_index(f) > 0),
    SignUpFieldRule("password", "the form's first password field, unless its names say confirm, repeat or again",
                    lambda f, v: f.type == "password" and v.password_index(f) == 0
                    and not CONFIRM_FIELD_WORDS.search(f.text)),
    SignUpFieldRule("email", "type=email or autocomplete=email",
                    lambda f, v: f.type == "email" or (f.type in TEXT_TYPES and "email" in _tokens(f))),
    SignUpFieldRule("email", "names that say e-mail (and confirm-e-mail fields)",
                    lambda f, v: f.type in TEXT_TYPES and bool(EMAIL_WORDS.search(f.text))),
    SignUpFieldRule("username", "autocomplete=username or names that say user name, login or nickname",
                    lambda f, v: f.type in TEXT_TYPES and ("username" in _tokens(f)
                                                            or bool(USERNAME_WORDS.search(f.text)))),
)


def role_of(f: signin.Field, view: FormView) -> str | None:
    """The field's role by SIGNUP_FIELD_RULES (the first rule that matches), or None."""
    return next((r.role for r in SIGNUP_FIELD_RULES if r.test(f, view)), None)


def required(x: Any) -> bool:
    """Required by its attribute (required, aria-required) or by its label (a '*', "required" and the like)."""
    return bool(getattr(x, "required", False)) or any("*" in n for n in x.names) or bool(REQUIRED_WORDS.search(x.text))


def label(x: Any) -> str:
    return re.sub(r"[\s*:]+$", "", str(x.names[0] if x.names else getattr(x, "type", "") or "a field")).strip()[:60]


@dataclass
class Plan:
    anchor: signin.Field | None = None          # the field whose form is submitted (the password field)
    roles: dict[str, list] = field(default_factory=dict)
    asked: list[str] = field(default_factory=list)    # required controls Scout cannot fill truthfully (their labels)
    terms: list = field(default_factory=list)          # the terms boxes (signin.Box)
    terms_blocked: bool = False
    problem: str | None = None


NO_FORM = "browser_open the site's sign-up page (the form with the password field), then sign_up"


def plan(s: signin.Survey, *, terms_ok: bool) -> Plan:
    """What the form asks for and how Scout fills it, by SIGNUP_FIELD_RULES; a problem, or what a person must fill."""
    pws = [f for f in s.fields if f.type == "password"]
    if not pws:
        return Plan(problem="no sign-up form with a password field on this page")
    if len({f.form for f in pws}) > 1:
        return Plan(problem="several forms on this page ask for a password; Scout cannot tell which one signs up")
    form = pws[0].form
    view = FormView([f for f in s.fields if f.form == form])
    if any("current-password" in _tokens(f) for f in pws):
        return Plan(problem="this is a sign-in form (it asks for the current password): use sign_in for a site "
                            "Scout has an account on")
    if len(pws) > 2:
        return Plan(problem="the form has more than two password fields; Scout cannot tell what each is for")
    out = Plan(anchor=pws[-1])
    for f in view.fields:
        role = role_of(f, view)
        if role:
            out.roles.setdefault(role, []).append(f)
        elif required(f):
            out.asked.append(label(f))
    if len(out.roles.get("password", [])) != 1:
        return Plan(problem="Scout cannot tell which field of the form takes the new password")
    if not out.roles.get("email"):
        return Plan(problem="the form asks for no e-mail address, and Scout signs up only with a mailbox it can read "
                            "the confirmation from")
    if len(out.roles.get("username", [])) > 1:
        return Plan(problem="the form has several user-name fields; Scout cannot tell what each is for")
    for b in s.boxes:
        if b.form != form:
            continue
        if is_terms(b):
            out.terms.append(b)
            if not terms_ok:
                out.terms_blocked = True
        elif required(b):
            out.asked.append(label(b))
    return out


SIGN_UP_SUBMIT = re.compile(r"(?<!\w)(sign ?up|register\w*|create( an| your| my)? account|join( now)?|get started|"
                            r"continue|next|submit|done|registrieren|konto erstellen|s inscrire|inscription|"
                            r"crear( una)? cuenta|registrarse|εγγραφ\w*)(?!\w)")
NOT_SIGN_UP = re.compile(r"(?<!\w)(sign ?in|log ?in|log on|search|cancel|back|google|facebook|apple|microsoft|github|"
                         r"passkey|show( password)?|hide( password)?|newsletter|subscribe)(?!\w)")


def _says_sign_up(b: signin.Button) -> bool:
    return bool(SIGN_UP_SUBMIT.search(b.text)) and not NOT_SIGN_UP.search(b.text)


SUBMIT_RULES: tuple[signin.SubmitRule, ...] = (
    signin.SubmitRule("the form's submit button saying sign up, register, create account or continue",
                      lambda b, f: b.submitter and b.form == f.form and _says_sign_up(b)),
    signin.SubmitRule("a button of the form saying sign up, register, create account or continue",
                      lambda b, f: b.form == f.form and _says_sign_up(b)),
    signin.SubmitRule("the form's only submit button, saying nothing else",
                      lambda b, f: b.submitter and b.form == f.form and f.form[1] >= 0 and not NOT_SIGN_UP.search(b.text),
                      by_words=False),
)


def submit_for(anchor: signin.Field, buttons: list) -> tuple[Any, str | None]:
    """The control that submits the sign-up form, by SUBMIT_RULES: (the button, None); (None, None): the form has no
    submit button (requestSubmit, or Enter outside any form); (None, why): refused."""
    for rule in SUBMIT_RULES:
        hit = [b for b in buttons if rule.test(b, anchor)]
        if rule.by_words is False and len(hit) > 1:
            continue
        if hit:
            return hit[0], None
    if anchor.form[1] >= 0 and any(b.submitter and b.form == anchor.form for b in buttons):
        return None, "Scout cannot tell which button of the form signs up"
    return None, None


# -- the page after the submit --------------------------------------------------------------------------------------

ADDRESS_WORDS = re.compile(
    r"(?<!\w)((disposable|temporary|throw ?away|burner|one ?time|trash) (e ?mail|mail|address|inbox)( address)?|"
    r"(e ?mail|address|domain)( address)? (is |was )?(not (allowed|accepted|supported|permitted|valid)|blocked|"
    r"blacklisted|banned|rejected|invalid)|(invalid|unsupported|blocked|unknown) (e ?mail|address|e ?mail domain)|"
    r"use (a |an |your )?(different|another|real|valid|permanent|work|personal) (e ?mail|address)|"
    r"(do not|don t|cannot|can t) accept (this|that|your|such) (e ?mail|address|domain)|"
    r"e ?mail provider (is )?not (allowed|supported)|wegwerf ?(e ?mail|adresse)|adresse (e ?mail )?(non valide|"
    r"invalide|temporaire)|correo (temporal|desechable|no valido))(?!\w)")
LIMIT_WORDS = re.compile(
    r"(?<!\w)(too many (attempts|requests|sign ?ups|accounts|registrations)|rate limit\w*|try again later|"
    r"temporarily (blocked|unavailable|locked)|(account|ip|address|you|your device) (has been |have been |is |are )?"
    r"(banned|blocked|suspended)|not allowed to (register|sign ?up|create)|(registrations?|sign ?ups?) (are |is )?"
    r"(closed|disabled|paused)|zu viele (versuche|anfragen)|trop de tentatives|demasiados intentos)(?!\w)")
EXISTS_WORDS = re.compile(
    r"(?<!\w)(already (registered|exists|in use|taken|signed up|have an account)|(account|user|e ?mail|address|"
    r"user ?name) (already )?(exists|is taken|is in use|is already registered)|an account with (this|that) "
    r"(e ?mail|address|user ?name)|bereits registriert|deja (utilise|inscrit)|ya (registrado|existe))(?!\w)")
CHECK_MAIL_WORDS = re.compile(
    r"(?<!\w)(check (your )?(e ?mail|inbox|mail ?box|mail)|we (have |ve )?(just )?sent (you )?(an? )?(e ?mail|message|"
    r"link|confirmation)|(confirmation|verification|activation) (e ?mail|link|message) (has been |was )?sent|"
    r"verify your (e ?mail|address|account)|confirm your (e ?mail|address|account|registration)|"
    r"activation (link|e ?mail)|posteingang|bestatigungs ?(e ?mail|link)|e ?mail de confirmation|"
    r"correo de confirmacion)(?!\w)")
CONFIRM_FAILED_WORDS = re.compile(
    r"(?<!\w)((link|token|code) (has |is |was )?(expired|invalid|not valid|already (been )?used)|(expired|invalid) "
    r"(link|token)|could ?n[o']?t (be )?(confirm|verif|activat)\w*|(confirmation|verification|activation) (failed|"
    r"error|unsuccessful)|ungultig|abgelaufen|lien (expire|invalide)|enlace (caducado|invalido))(?!\w)")


def _sentences(text: str) -> list[str]:
    """The text in sentences and lines, each normalised: a phrase never runs across two ("…has been blocked. Email")."""
    return [n for n in (normalise(x) for x in re.split(r"[.!?;:\n\r]+(?:\s|$)|\n", text or "")) if n]


def new_phrases(before: str, after: str, words: re.Pattern) -> bool:
    """A phrase of `words` in a sentence of the page after the submit that was not on it before."""
    was = {m.group(0) for t in _sentences(before) for m in words.finditer(t)}
    return any(m.group(0) not in was for t in _sentences(after) for m in words.finditer(t))


@dataclass(frozen=True)
class AfterFacts:
    """What the page shows after the submit (words count only when new since the submit)."""
    captcha: bool
    address_error: bool
    limit_error: bool
    exists_error: bool
    error: bool
    code_field: bool
    check_mail: bool
    password_field: bool
    same_site: bool


ACCEPTED = "accepted"         # not an outcome: the site took the form; the confirmation is awaited


@dataclass(frozen=True)
class PageRule:
    outcome: str              # a name of OUTCOMES, or ACCEPTED
    reason: str
    test: Callable[[AfterFacts], bool]


PAGE_RULES: tuple[PageRule, ...] = (
    PageRule("captcha", "the site showed a CAPTCHA or bot check after the submit", lambda f: f.captcha),
    PageRule("rejected-address", "the site did not accept the e-mail address (a temporary or unknown address)",
             lambda f: f.address_error),
    PageRule("failed", "the site limited or blocked the sign-up (too many attempts, a block or a ban)",
             lambda f: f.limit_error),
    PageRule("failed", "the site says an account with this address or user name exists already",
             lambda f: f.exists_error),
    PageRule("failed", "the site showed an error after the submit", lambda f: f.error),
    PageRule("unconfirmed", "the site asks for a code sent by mail; Scout follows confirmation links only",
             lambda f: f.code_field),
    PageRule(ACCEPTED, "the site says it sent a confirmation message", lambda f: f.check_mail and f.same_site),
    PageRule("failed", "the sign-up form is still on the page, with nothing Scout understands",
             lambda f: f.password_field),
    PageRule("failed", "the page left the site after the submit", lambda f: not f.same_site),
    PageRule(ACCEPTED, "the sign-up form is gone and no error shows", lambda f: True),
)


def after_submit(facts: AfterFacts) -> PageRule:
    """The first rule of PAGE_RULES that matches (the last one always does)."""
    return next(r for r in PAGE_RULES if r.test(facts))


# -- the outcomes -----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Outcome:
    name: str
    meaning: str
    handoff: bool             # it ends in a hand-off to a person
    mark: str                 # the vault entry's mark after a submit ("": confirmed; before a submit it is removed)
    next: str                 # what the model is told to do next


NEXT_SIGNED = "sign_in if the site asks you to sign in"
NEXT_PERSON = "a person takes over (the task waits for them)"
NEXT_NO_RETRY = ("Do not sign up on this site again: Scout makes one account per site. Report it, or hand_to_human "
                 "if a person can sign up themselves.")

OUTCOMES: dict[str, Outcome] = {
    "confirmed": Outcome("confirmed", "the account is made and confirmed; its credentials are in the vault", False,
                         "", NEXT_SIGNED),
    "rejected-address": Outcome("rejected-address", "the site did not accept the address", True, "failed",
                                NEXT_PERSON),
    "captcha": Outcome("captcha", "the site showed a CAPTCHA or bot check, which Scout never solves", True,
                       "pending", NEXT_PERSON),
    "needs-person": Outcome("needs-person", "the form asks for what only a person may give (personal data, terms, "
                            "payment details or an identity document)", True, "pending", NEXT_PERSON),
    "unconfirmed": Outcome("unconfirmed", "no confirmation link came from the mailbox in time", True, "pending",
                           NEXT_PERSON),
    "failed": Outcome("failed", "the sign-up failed (with the reason)", False, "failed", NEXT_NO_RETRY),
}
STATES = (*OUTCOMES, "pending")    # what a register entry can say


def outcome_of(name: str) -> Outcome:
    """The one function that reads OUTCOMES (an unknown name counts as a failure)."""
    return OUTCOMES.get(name) or OUTCOMES["failed"]


@dataclass
class Result:
    signed_up: bool
    outcome: str                     # a name of OUTCOMES, or "refused" (stopped before anything was tried)
    reason: str = ""
    next: str = ""
    gate: str | None = None          # the Q8 gate of a refusal
    submitted: bool = False
    handoff: dict | None = None      # hand_to_human's arguments, when it ends in a hand-off
    entry: str | None = None         # the vault entry's name (never a secret)
    notes: list = field(default_factory=list)   # what the user is told besides the outcome (never a secret)

    def for_model(self) -> dict:
        if self.signed_up:
            return {"signed_up": True}
        return {"signed_up": False, "reason": self.reason, "next": self.next}


def refused(reason: str, next_: str = "hand_to_human, or report it", gate: str | None = None) -> Result:
    return Result(False, "refused", reason, next_, gate=gate)


EXCLUDED_NEXT = "report it, or hand_to_human if a person may sign up there"
ONCE_FIX = ("use sign_in with the site's vault entry if it has one; if Scout has no account there, the user removes "
            "the register entry (python -m scout signups remove SITE)")


# -- the checks before anything --------------------------------------------------------------------------------------

def entry_name(domain: str, taken: Any) -> str:
    """A vault entry name for the site: the domain when it is a valid name, else a shortened form; unique."""
    base = domain if SITE_NAME_RE.fullmatch(domain) else (re.sub(r"[^A-Za-z0-9._-]+", "-", domain).strip("-._")[:56]
                                                          or "site")
    base = base[:56]
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    return name


def check(site: str, url: str | None, *, tor: bool, state: dict, store: Any, register: Register,
          remember: Remember) -> tuple[str, Result | None, Provider | None]:
    """The checks before anything is typed: (the site's domain, None, the mailbox provider) or (…, the refusal,
    None). Nothing is written here."""
    raw = str(site or "").strip()
    if not raw:
        return raw, refused("sign_up needs the site's domain (site: example.org)", "call sign_up with the site's "
                                                                                   "domain"), None
    try:
        domain = sitematch.normalize_domain(raw)
    except sitematch.SiteError as e:
        return raw, refused(f"{raw[:80]!r} is not a domain Scout can sign up on ({e})", "call sign_up with the "
                                                                                         "site's domain"), None
    try:
        excluded = excluded_domains()
        terms_allowed()
        choice = mailbox_choice()
    except SignUpError as e:
        return domain, refused(str(e)[:400], "report it: the user fixes the setting", gate="signup-setup"), None
    hit = excluded_by(domain, url, excluded)
    if hit:
        what = domain if sitematch.host_matches(domain, hit) else f"the page ({sitematch.host_of(url)})"
        return domain, refused(f"{what} is excluded from sign-ups: SCOUT_SIGNUP_EXCLUDE lists {hit} (and so its "
                               "subdomains)", EXCLUDED_NEXT, gate="signup-excluded"), None
    why = signin.url_problem(url, (domain,))
    if why:
        return domain, refused(f"the browser's page is not on {domain}: {why}", f"browser_open the sign-up page of "
                               f"{domain}, then sign_up", gate="signup-domain"), None
    tried = [x for x in state.get("sign_ups") or [] if same_site(str(x.get("site") or ""), domain)
             and x.get("outcome") != "refused"]
    if len(tried) >= ATTEMPT_LIMIT:
        return domain, refused(f"a sign-up on {domain} was already tried in this task ({tried[0].get('outcome')}: "
                               f"{str(tried[0].get('reason') or '')[:160]}); Scout tries a site once",
                               NEXT_NO_RETRY, gate="signup-once"), None
    try:
        entries = store.entries()
    except Exception as e:  # noqa: BLE001 - a vault Scout cannot read: it cannot tell whether an account exists
        return domain, refused(f"the vault could not be read, so Scout cannot tell whether it has an account on "
                               f"{domain}: {str(e)[:300]}", "report it: the user fixes the vault",
                               gate="signup-setup"), None
    for e in entries.values():
        if any(same_site(d, domain) or same_site_url(url, d) for d in e.domains):
            exact = any(sitematch.overlap(d, domain) or (url and sitematch.url_matches(url, d)) for d in e.domains)
            if getattr(e, "is_mailbox", False) and not exact:
                return domain, refused(f"{domain} shares a registrable domain with your own mailbox (vault entry "
                                       f"{e.site}, {', '.join(e.domains)}), and for the one-account rule Scout counts "
                                       "them as one site; Scout makes one account per site",
                                       "report it, or hand_to_human if a person may sign up there",
                                       gate="signup-once"), None
            if e.signup == "pending":
                why = f"a sign-up on {domain} is not confirmed yet (vault entry {e.site})"
            elif e.signup == "failed":
                why = f"the site turned down Scout's sign-up on {domain} (vault entry {e.site})"
            elif e.signup:
                why = f"the vault entry {e.site} for {domain} carries a sign-up mark Scout does not know"
            else:
                why = f"the vault has an account for {domain} (entry {e.site}): use sign_in"
            return domain, refused(why + "; Scout makes one account per site", f"sign_in (site: {e.site}) if the "
                                   "account works; never a second account", gate="signup-once"), None
    try:
        why = register.blocking(domain, url)
    except SignUpError as e:
        return domain, refused(str(e)[:400], "report it: the user fixes the register", gate="signup-setup"), None
    if why:
        return domain, refused(why, NEXT_NO_RETRY, gate="signup-once"), None
    try:
        provider = provider_for(choice, tor=tor, remember=remember, store=store)
    except MailboxRefused as e:
        return domain, refused(f"{e}; IMAP never goes around Tor", "report it: with Tor on, only a mailbox that goes "
                               "through Tor (SCOUT_SIGNUP_MAILBOX=mailtm) can be used", gate="signup-mailbox"), None
    except SignUpError as e:
        return domain, refused(str(e)[:400], "report it: the user fixes the mailbox setting",
                               gate="signup-setup"), None
    return domain, None, provider


# -- the sign-up itself ---------------------------------------------------------------------------------------------

class SignUp(signin.SignIn):
    """One sign-up on the browser's current page, with S3's parts: the survey, the checks at the moment of each fill
    and press, the request guard, POST only, no new-tab target. `account` is the vault entry being made (its site
    name and domains; the user name and password are filled in here). The browser steps run on the runner's loop,
    the approval gate (`approve`) and the mailbox on the caller's thread."""

    KIND = "sign-up"

    def __init__(self, runner: Any, account: Any, approve: Callable, *, provider: Provider, tor: bool,
                 secrets: Any, guard: Any, register: Register, store: Any, task_id: str, terms_ok: bool,
                 excluded: tuple[str, ...] = (), client_factory: Callable[..., Any] | None = None):
        super().__init__(runner, account, approve, secrets=secrets, guard=guard)
        from .net import http_client
        self.provider, self.tor, self.register, self.store = provider, tor, register, store
        self.task_id, self.terms_ok, self.excluded = task_id, terms_ok, tuple(excluded)
        self.client_factory = client_factory or http_client
        self.domain = account.domains[0]
        self.box: Mailbox | None = None
        self.name = ""                        # the generated user name, when the form asks for one
        self.in_vault = False
        self.vault_problem: str | None = None

    # S3's pieces, with this tool's words
    def _summary(self, caption: str, url: str) -> str:
        return f'Sign up on {self.domain} ("{caption}") on {url}'

    def _not_approved(self) -> signin.Result:
        return signin.refused("the approval gate did not approve the sign-up's submit", "hand_to_human, or ask the "
                              "person to approve it when asked")

    def _remember(self) -> None:          # each secret is registered the moment it exists (`remember`)
        pass

    def remember(self, value: str, kind: str) -> None:
        """A secret of this sign-up: to the task's scrubber and (but a user name or an address) the request guard."""
        if not isinstance(value, str) or not value:
            return
        self.secrets.add(value, kind)
        if kind != "username":
            self.guard.add(value, "password")

    def _excluded_url(self, *urls: Any) -> str | None:
        """Why one of these URLs (the page, a frame, a form's target) is on an excluded site (SCOUT_SIGNUP_EXCLUDE),
        or None."""
        for u in urls:
            host = sitematch.host_of(str(u)) if u else None
            hit = next((x for x in self.excluded if sitematch.host_matches(host, x)), None)
            if hit:
                return f"{host} is excluded from sign-ups: SCOUT_SIGNUP_EXCLUDE lists {hit} (and so its subdomains)"
        return None

    def _live_problem(self, live: Any, secret_step: bool) -> signin.Result | None:
        """S3's checks at the moment of use, and the element's document, its form's target and every submitter's
        target (hidden or not, as S3 reads them) off the excluded sites."""
        problem = super()._live_problem(live, secret_step)
        if problem is None and isinstance(live, dict):
            subs = live.get("submitters") if live.get("form") else None
            actions = [b.get("action") for b in subs if isinstance(b, dict)] if isinstance(subs, list) else []
            why = self._excluded_url(live.get("doc"), live.get("action") if live.get("form") else None, *actions)
            if why:
                problem = signin.refused(why, EXCLUDED_NEXT, gate="signup-excluded")
        return problem

    def _from_sign_in(self, r: signin.Result) -> Result:
        gate = {"sign-in-domain": "signup-domain"}.get(r.gate or "", r.gate)
        return Result(False, "failed", r.reason.replace("sign-in", "sign-up"), r.next.replace("sign_in", "sign_up"),
                      gate=gate, submitted=self.submitted)

    def _hand(self, outcome: str, s: Any, reason: str, steps: list[str]) -> Result:
        return Result(False, outcome, reason, NEXT_PERSON, submitted=self.submitted,
                      handoff={"reason": reason, "url": getattr(s, "url", None) or self.r.current_url(),
                               "steps": steps})

    def _mailbox_text(self) -> str:
        if self.box is None:
            return "the mailbox"
        if self.box.provider == "own":
            return f"your own mailbox (vault entry {self.box.entry})"
        return (f"the {self.box.provider} mailbox whose address and password are in the vault entry {self.entry.site} "
                f"(python -m scout signups mail {self.domain} prints its address and its messages' links)")

    def run(self) -> Result:  # type: ignore[override]
        self.remember(self.entry.password, "password")
        try:
            self._watch()
        except Exception:  # noqa: BLE001 - without the guard, nothing is typed
            r = Result(False, "failed", "Scout could not watch the page's requests, so it does not sign up",
                       "hand_to_human")
            self._settle(r)
            return r
        self.guard.active = True
        try:
            r = self._run()
        except signin.Stop as e:
            r = self._from_sign_in(e.result)
        except Exception:  # noqa: BLE001 - never an exception's text (it could quote what was typed)
            r = Result(False, "failed", "the browser failed during the sign-up", "hand_to_human",
                       submitted=self.submitted)
        if self.blocked:
            r = Result(False, "failed", "the page tried to send the new account's password to another site; Scout "
                       "blocked the request and stopped", NEXT_NO_RETRY, gate="signup-domain", submitted=self.submitted)
        if not r.signed_up:                   # no filled field is left for a script to send
            self._clear(every=True)
        self.guard.active = False
        r.submitted = r.submitted or self.submitted
        if r.outcome == "refused":
            r.outcome = "failed"
        self._settle(r)
        return r

    def _run(self) -> Result:
        s = self._survey()
        if s.problem:
            return Result(False, "failed", s.problem, NO_FORM, gate="signup-domain")
        why = self._excluded_url(s.url)       # the page as it is now (a redirect after the site-profile move)
        if why:
            return Result(False, "failed", why, EXCLUDED_NEXT, gate="signup-excluded")
        if s.captcha:
            return self._hand("captcha", s, f"Sign-up on {self.domain}: the page shows a CAPTCHA or bot check, which "
                              "Scout never solves. A person signs up, or decides not to.",
                              ["Open the URL in the live view or the browser window", "Solve the check",
                               "Sign up with an address of your own, or leave it",
                               "Resume the task"])
        p = plan(s, terms_ok=self.terms_ok)
        if p.problem:
            return Result(False, "failed", p.problem, NO_FORM)
        frame = getattr(p.anchor.frame, "url", None) if p.anchor.frame is not None else None
        why = self._excluded_url(s.url, frame, s.form_actions.get(p.anchor.form))
        if why:
            return Result(False, "failed", why, EXCLUDED_NEXT, gate="signup-excluded")
        if p.asked or p.terms_blocked:
            asked = list(p.asked) + (["accept the site's terms"] if p.terms_blocked else [])
            why = ("Scout never invents personal data" if p.asked else "") + \
                  ("; " if p.asked and p.terms_blocked else "") + \
                  ("SCOUT_SIGNUP_ACCEPT_TERMS is not yes" if p.terms_blocked else "")
            return self._hand("needs-person", s, f"Sign-up on {self.domain}: the form asks for "
                              f"{', '.join(asked)}, which Scout does not give ({why}). A person signs up, or "
                              "decides not to.",
                              ["Open the URL in the live view or the browser window",
                               f"Fill in: {', '.join(asked)}", "Sign up with an address of your own, or leave it",
                               "Resume the task"])
        facts = self._facts(p.anchor)
        if facts is None:
            return Result(False, "failed", "Scout could not read the page's facts (whether it asks for payment "
                          "details or an identity document), so it does not sign up on it", "hand_to_human")
        pay, ident = page_kinds(facts.get("page"))
        if pay or ident:
            what = "payment details" if pay else "an identity document"
            return self._hand("needs-person", s, f"Sign-up on {self.domain}: the page asks for {what}, which stays "
                              "with the person. A person signs up, or decides not to.",
                              ["Open the URL in the live view or the browser window", f"Decide on the {what}",
                               "Resume the task"])
        button, why = submit_for(p.anchor, s.buttons)
        if why:
            return Result(False, "failed", why, "hand_to_human")
        why = self._excluded_url(button.action if button is not None else None)
        if why:
            return Result(False, "failed", why, EXCLUDED_NEXT, gate="signup-excluded")
        self._gate(s, p.anchor, button)                      # the approval gate (raises signin.Stop when denied)
        self._account(p)
        self._filled = []
        fills = [(f, lambda: self.box.address, "e-mail") for f in p.roles["email"]]
        fills += [(f, lambda: self.name, "user name") for f in p.roles.get("username", [])]
        fills += [(f, lambda: self.entry.password, "password")
                  for f in p.roles["password"] + p.roles.get("confirm", [])]
        try:
            for f, value, what in fills:
                self._fill(f, value, what, button, True)
            for b in p.terms:
                self._tick(b, button)
            self.register.finish(self.domain, "pending", submitted=True, task=self.task_id, entry=self.entry.site,
                                 reason="submitted; waiting for the confirmation")
            self._press(button, p.anchor, True)
        except signin.Stop:
            self._clear()
            raise
        return self._after(s)

    def _account(self, p: Plan) -> None:
        """The mailbox, the user name, and the pending vault entry (before anything is typed or submitted)."""
        try:
            with self.client_factory(self.tor) as client:
                self.box = self.provider.create(client)
        except SignUpError as e:
            raise signin.Stop(signin.refused(f"the mailbox could not be made: {str(e)[:400]}", "report it, or "
                                             "hand_to_human", gate="signup-setup")) from None
        except Exception as e:  # noqa: BLE001 - a Tor route that would not open (TorUnavailable) and the like
            tor = "; with Tor on, Scout never goes around it" if self.tor else ""
            raise signin.Stop(signin.refused(f"the mailbox could not be reached ({type(e).__name__}: "
                                             f"{str(e)[:200]}){tor}", "report it, or hand_to_human",
                                             gate="signup-setup")) from None
        self.name = make_name() if p.roles.get("username") else ""
        self.remember(self.name, "username")
        self.entry.username = self.box.address          # the form always has an e-mail field (plan)
        self.entry.mail = self.box.to_dict()
        if self.name:
            self.entry.mail["username"] = self.name
        self.entry.signup = "pending"
        if not self._save_entry():
            raise signin.Stop(signin.refused(f"the new account's credentials could not be stored in the vault "
                                             f"({self.vault_problem}), so Scout does not submit the form",
                                             "report it: the user fixes the vault", gate="signup-setup"))

    def _save_entry(self) -> bool:
        """Write the entry being made to the vault (replacing the earlier write of it). False, with the cause in
        vault_problem, when the vault could not be written."""
        from . import vault
        self.vault_problem = None
        try:
            self.store.add(self.entry, replace=self.in_vault)
            self.in_vault = True
            return True
        except (vault.VaultError, OSError) as e:
            self.vault_problem = str(e)[:300]
            return False

    def _tick(self, b: Any, button: Any) -> None:
        """Tick a terms box (only when SCOUT_SIGNUP_ACCEPT_TERMS=yes), after the same checks as a fill."""
        async def go():
            f = signin.Field(k=b.k, type="checkbox", autocomplete="", names=b.names, form=b.form, frame=b.frame)
            h, _ = await self._checked(f, button, secret_step=True)
            self._check_input()
            await h.check(timeout=input_guard.timeout_ms(signin.FILL_TIMEOUT_MS))
        try:
            self.r.run(go(), timeout=30)
        except signin.Stop:
            raise
        except Exception:  # noqa: BLE001
            raise signin.Stop(signin.refused("could not tick the terms box", "hand_to_human")) from None

    def _after(self, before: Any) -> Result:
        s = self._survey()
        why = self._excluded_url(s.url)
        if why:                               # the submit led to an excluded subdomain: Scout goes no further
            return Result(False, "failed", f"after the submit the page moved to an excluded site: {why}",
                          NEXT_NO_RETRY, gate="signup-excluded", submitted=True)
        same = not s.problem
        left = bool(s.passwords())
        facts = AfterFacts(
            captcha=s.captcha,
            address_error=new_phrases(before.text, s.text, ADDRESS_WORDS),
            limit_error=new_phrases(before.text, s.text, LIMIT_WORDS),
            exists_error=new_phrases(before.text, s.text, EXISTS_WORDS),
            error=same and signin.sign_in_errors(before, s, fields_left=left),
            code_field=bool(signin.code_fields(s.fields)),
            check_mail=new_phrases(before.text, s.text, CHECK_MAIL_WORDS),
            password_field=left, same_site=same)
        rule = after_submit(facts)
        if rule.outcome == "captcha":
            return self._hand("captcha", s, f"Sign-up on {self.domain}: after the submit the site shows a CAPTCHA or "
                              "bot check, which Scout never solves. The account's credentials are in the vault entry "
                              f"{self.entry.site} (marked pending).",
                              ["Open the URL in the live view or the browser window", "Solve the check",
                               "Resume the task"])
        if rule.outcome == "rejected-address":
            return self._hand("rejected-address", s, f"Sign-up on {self.domain}: {rule.reason}. Scout does not try "
                              "another address (one account per site). A person signs up with an address of their "
                              "own, or decides not to.",
                              ["Open the URL in the live view or the browser window",
                               "Sign up with an address of your own, or leave it", "Resume the task"])
        if rule.outcome == "unconfirmed":
            return self._unconfirmed(s, rule.reason)
        if rule.outcome != ACCEPTED:
            return Result(False, rule.outcome, rule.reason, outcome_of(rule.outcome).next, submitted=True)
        self.guard.active = False                     # light from here on: the page waits, Scout reads the mail
        return self._confirm(s)

    def _unconfirmed(self, s: Any, why: str) -> Result:
        return self._hand("unconfirmed", s, f"Sign-up on {self.domain}: {why}. The account is not confirmed. The "
                          f"confirmation goes to {self._mailbox_text()}.",
                          ["Read the mailbox and open the site's confirmation link (or enter its code) yourself",
                           "Resume the task (sign_in works once the account is confirmed)"])

    def _confirm(self, s: Any) -> Result:
        try:
            link, why = self._wait_for_link()
        except SignUpError as e:
            return self._unconfirmed(s, f"the mailbox could not be read ({str(e)[:300]})")
        except Exception as e:  # noqa: BLE001 - a Tor route that would not open, and the like
            return self._unconfirmed(s, f"the mailbox could not be reached ({type(e).__name__})")
        if link is None:
            return self._unconfirmed(s, why)
        self.remember(link, "password")               # the link and its token: never recorded, never shown
        for part in secret_parts(link):
            self.remember(part, "password")
        try:
            opened = self.r.run(self.r._goto(link), timeout=120)
        except Exception:  # noqa: BLE001
            opened = {"error": "the browser failed"}
        if not isinstance(opened, dict) or opened.get("error"):
            return self._unconfirmed(s, "the confirmation link did not open")
        status = opened.get("http_status")
        if isinstance(status, int) and status >= 500:
            return self._unconfirmed(s, f"the confirmation link answered with a server error (HTTP {status})")
        if isinstance(status, int) and status >= 400:
            return Result(False, "failed", f"the site did not accept the confirmation link (HTTP {status})",
                          NEXT_NO_RETRY, submitted=True)
        page = self._survey()
        if page.problem:
            return self._unconfirmed(page, "the confirmation link led off the site")
        why = self._excluded_url(page.url)
        if why:                               # a redirect to an excluded subdomain: never taken as a confirmation
            r = self._unconfirmed(page, f"the confirmation link led to an excluded site ({why})")
            r.gate = "signup-excluded"
            return r
        if page.captcha:
            return self._hand("captcha", page, f"Sign-up on {self.domain}: the confirmation page shows a CAPTCHA or "
                              "bot check, which Scout never solves.",
                              ["Open the URL in the live view or the browser window", "Solve the check",
                               "Resume the task"])
        if new_phrases("", page.text, CONFIRM_FAILED_WORDS) or \
                signin.sign_in_errors(signin.Survey(), page, fields_left=bool(page.passwords())):
            return Result(False, "failed", "the site did not accept the confirmation link (the page shows an "
                          "error)", NEXT_NO_RETRY, submitted=True)
        if signin.new_errors("", page.class_alerts):     # an error box (informational ones are none)
            return self._unconfirmed(page, "the confirmation page shows an error box; Scout cannot tell whether the "
                                     "account is confirmed")
        if signin.code_fields(page.fields):
            return self._unconfirmed(page, "the confirmation page asks for a code; Scout follows confirmation "
                                     "links only")
        return Result(True, "confirmed", "the confirmation link was accepted", NEXT_SIGNED, submitted=True)

    def _wait_for_link(self) -> tuple[str | None, str]:
        """Poll the mailbox until CONFIRM_SECONDS: the first message with a confirmation link on the site wins.
        Messages are read in memory only; links elsewhere are ignored."""
        deadline = time.monotonic() + CONFIRM_SECONDS
        got = 0
        with self.client_factory(self.tor) as client:
            for mid in self.provider.wait(client, self.box, seen=set(), deadline=deadline, interval=POLL_SECONDS):
                got += 1
                link = confirmation_link(self.provider.read(client, self.box, mid), self.entry.domains,
                                         self.excluded)
                if link:
                    return link, ""
        if got:
            return None, (f"{got} message(s) came, but none held a confirmation link on {self.domain} (links to "
                          "other sites and to excluded ones are never opened)")
        return None, f"no message came within {CONFIRM_SECONDS // 60 or 1} minute(s)"

    def _settle(self, r: Result) -> None:
        """The vault entry, the mailbox and the register after the outcome. Before a submit, nothing exists at the
        site: the entry and the mailbox go, and the register says so (a clean failure, or a hand-off before
        anything was typed). After a submit: the entry is marked by the outcome (OUTCOMES) and stays."""
        o = outcome_of(r.outcome)
        if self.in_vault:
            if r.submitted:
                self.entry.signup = o.mark if r.outcome in OUTCOMES else "failed"
                if not self._save_entry():      # the entry stays as written before the submit (marked pending)
                    note = (f"the vault entry {self.entry.site} could not be updated to the outcome "
                            f"({self.vault_problem}); it still says pending, which blocks a second sign-up as "
                            "well. Fix: check the vault (python -m scout vault list shows the mark); the account's "
                            "credentials are in that entry")
                    r.reason = f"{r.reason} ({note})" if r.reason else note
                    r.notes.append(note)
                r.entry = self.entry.site
            else:
                try:
                    self.store.remove(self.entry.site)
                    self.in_vault = False
                except Exception:  # noqa: BLE001 - it stays, marked pending: no second sign-up either way
                    r.entry = self.entry.site
        if self.box is not None and not r.submitted and self.box.provider != "own":
            try:
                with self.client_factory(self.tor) as client:
                    self.provider.discard(client, self.box)
            except Exception:  # noqa: BLE001 - an unused throwaway address that stays is harmless
                pass
        name = r.outcome if r.outcome in OUTCOMES else "failed"
        try:
            self.register.finish(self.domain, name, submitted=r.submitted, reason=r.reason, task=self.task_id,
                                 entry=r.entry)
        except Exception as e:  # noqa: BLE001 - the vault entry (when one stays) still stops a second sign-up
            r.reason += f" (the sign-up register could not be written: {str(e)[:200]})"


def from_refusal(r: Any) -> Result:
    """A refusal of S3's site-profile step (signin.Result) as a sign-up refusal."""
    return Result(False, "refused", str(r.reason).replace("sign-in", "sign-up"), str(r.next).replace("sign_in",
                                                                                                    "sign_up"),
                  gate=r.gate)


def secrets_of(entry: Any) -> list[tuple[str, str]]:
    """The secrets of a vault entry sign_up made, for the scrubber of a resumed task: (value, kind)."""
    out = [(entry.username, "username"), (entry.password, "password")]
    mail = entry.mail or {}
    out += [(str(mail.get(k) or ""), "username") for k in ("address", "username")]
    out += [(str(mail.get(k) or ""), "password") for k in ("password", "token")]
    return [(v, k) for v, k in out if v]
