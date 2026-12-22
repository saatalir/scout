"""Approval policy (V2 S4): what an action is, and who approves it under the task's approval mode.

The mode is the task's own (`TaskRecord.approvals`), from its first run to its last:

    auto   Scout approves irreversible actions itself and records each one (the default)
    ask    the person approves each irreversible action
    deny   a dry run: nothing irreversible happens (forms are filled, never submitted)

`SCOUT_APPROVALS` is only the default for a new task (`run --approvals` sets it); a resumed run uses the record's
mode and nothing else. `SCOUT_AUTO_APPROVE_DOMAINS="example.org,forms.example.com"` limits auto approvals to those
sites and their subdomains (empty = any site).

What an action is decides more than the mode. ACTION_CLASSES is one ordered table; the first class that matches
an `Action` decides, and its rule says what happens under each mode:

    payment       pay, buy, checkout, order, donate, billing, card numbers: the person, in every mode
    identity      a passport, an identity card, a selfie, "verify your identity": the person, in every mode
    sign-in       declared by the caller (S3's sign_in, after its own domain check): no approval, in any mode
    no-change     a GET or search form whose names say nothing like send, delete or confirm: no approval
    irreversible  everything else: approved (auto, within the domain limit), asked (ask) or denied (deny)

"The person" means asked on the terminal: with no terminal (an unattended run) it is denied. In deny mode a payment
or identity action is denied without asking. Hard limits that no mode or class lifts: Scout never types passwords
and never gets past CAPTCHAs (AGENTS.md).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from typing import Callable
from urllib.parse import urlparse

from dotenv import load_dotenv

from .config import ROOT

MODES = ("ask", "auto", "deny")
DEFAULT_MODE = "auto"

# Payment: in any of the action's texts (summary, the element's names, the form's names and fields).
PAYMENT = re.compile(
    r"\b(pay|payment|pay now|purchase|buy|buy now|checkout|check out|place (the |your |my )?order|order now|"
    r"(?<!sort )(?<!in )order(?! by\b)(?! to\b)|subscribe and pay|donate|donation|billing|transfer money|"
    r"(credit|debit|bank|payment|gift|prepaid)[- ]?cards?|cards? (number|details|holder|info)|cardholder|"
    r"save (my |this |the )?card|add (a |new |my )?card|cvv|cvc|iban|cc-(number|csc|exp)\w*)\b", re.I)
# Identity documents and identity checks.
IDENTITY = re.compile(
    r"\b(passport|identity (card|document|check|verification)|id (card|document|check|verification)|"
    r"national id|proof of identity|verify (your |my )?identity|identity verify|driving licen[cs]e|"
    r"driver'?s licen[cs]e|national insurance|social security|ssn|selfie|kyc)\b", re.I)
# Words that make a GET or search form something other than a lookup (checked in the element's and the form's
# names only, never the model's summary, which often says "submit"). Plain "submit" counts: a form whose button
# says only that is not known to change nothing.
CHANGES = re.compile(
    r"\b(send|post|publish|delete|remove|erase|apply|submit|register|sign ?up|join|log ?in|sign ?in|confirm|"
    r"accept|agree|approve|book|reserve|subscribe|unsubscribe|cancel|save|update|upload|create|add|edit|change|"
    r"reset|comment|reply|vote|rate|review|report|share|invite|follow|claim|redeem|request|contact|message|"
    r"transfer|order|pay|buy|purchase|checkout|donate)\b", re.I)
URL = re.compile(r"\b(https?://|www\.)\S+", re.I)
# Inputs that never belong to a lookup.
NOT_LOOKUP_INPUTS = ("password", "file")


@dataclass(frozen=True)
class FormFacts:
    """What the caller found out about the form an action submits. None = not known; unknown never makes an
    action `no-change`."""
    method: str | None = None                 # "get", "post", "dialog" (the submitter's formmethod if it has one)
    search: bool | None = None                # role=search (on it or around it), <search>, or an input type=search
    input_types: tuple[str, ...] | None = None  # the types of the form's controls
    names: tuple[str, ...] = ()               # the form's own names: aria-label, name, id, title, its action URL
    fields: tuple[str, ...] = ()              # its fields' labels, names, placeholders, autocomplete (never values)
    scripted: bool | None = None              # an inline onsubmit on the form or onclick on the element


@dataclass(frozen=True)
class Action:
    """One action that may need approval, as its caller knows it. A caller that knows nothing more passes the
    summary (and the URL)."""
    summary: str
    url: str | None = None
    names: tuple[str, ...] = ()               # every name of the element (Q9: aria, label, text, title, alt)
    form: FormFacts | None = None
    kind: str | None = None                   # a class the caller declares itself, e.g. "sign-in" (S3)

    def texts(self) -> list[str]:
        """Every text of the action: what payment and identity are read from. A page address in the summary is
        left out (a search box on a page named /checkout is not a payment); the form's action URL is kept."""
        f = self.form or FormFacts()
        return [t for t in (URL.sub(" ", self.summary), *self.names, *f.names, *f.fields) if t.strip()]


def _payment(a: Action) -> bool:
    return any(PAYMENT.search(t) for t in a.texts())


def _identity(a: Action) -> bool:
    return any(IDENTITY.search(t) for t in a.texts())


def _sign_in(a: Action) -> bool:
    return a.kind == "sign-in"


def _changes_nothing(a: Action) -> bool:
    """Only positive facts: a GET or search form, no inline script, no password or file input, and no name of the
    element or of the form that says it sends, deletes, confirms or the like."""
    f = a.form
    if f is None or f.input_types is None or f.scripted is not False:
        return False
    if not (f.method == "get" or f.search is True):
        return False
    if any(t in NOT_LOOKUP_INPUTS for t in f.input_types):
        return False
    return not any(CHANGES.search(t) for t in (*a.names, *f.names))


def _always(a: Action) -> bool:
    return True


# What happens to an action of a class, per mode:
ALLOW = "allow"        # no approval needed: it goes ahead
PERSON = "person"      # the person decides; with no terminal, denied
AUTO = "auto"          # Scout approves it, within SCOUT_AUTO_APPROVE_DOMAINS
DENY = "deny"          # denied (a dry run)


@dataclass(frozen=True)
class ActionClass:
    name: str
    matches: Callable[[Action], bool]
    rule: dict[str, str]                       # mode -> ALLOW | PERSON | AUTO | DENY
    gate: str = "approval-person"              # the Q8 gate when the person does not approve it


ACTION_CLASSES: tuple[ActionClass, ...] = (
    ActionClass("payment", _payment, {"auto": PERSON, "ask": PERSON, "deny": DENY}, "approval-payment"),
    ActionClass("identity", _identity, {"auto": PERSON, "ask": PERSON, "deny": DENY}, "approval-identity"),
    ActionClass("sign-in", _sign_in, {"auto": ALLOW, "ask": ALLOW, "deny": ALLOW}),
    ActionClass("no-change", _changes_nothing, {"auto": ALLOW, "ask": ALLOW, "deny": ALLOW}),
    ActionClass("irreversible", _always, {"auto": AUTO, "ask": PERSON, "deny": DENY}),
)


def classify(action: Action) -> ActionClass:
    """The first class in ACTION_CLASSES that matches."""
    return next(c for c in ACTION_CLASSES if c.matches(action))


@dataclass
class Decision:
    approved: bool
    how: str                     # "human", "auto", "not needed (<class>)", or why it was denied
    gate: str | None = None      # Q8: the gate that denied it (a key of scout.hints.GATES); None when approved
    cls: str = "irreversible"    # the action class that decided (ACTION_CLASSES)


def check_mode(mode: str) -> str:
    if mode not in MODES:
        raise ValueError(f"SCOUT_APPROVALS must be one of {MODES}, got {mode!r}")
    return mode


def setting() -> str:
    """The user's SCOUT_APPROVALS (the default for a new task), else auto."""
    load_dotenv(ROOT / ".env", override=False)
    return check_mode((os.getenv("SCOUT_APPROVALS") or DEFAULT_MODE).strip().lower())


def retired_payments_note() -> str | None:
    """SCOUT_AUTO_APPROVE_PAYMENTS is retired (S4): a note for `run` and `resume` when it is still set."""
    load_dotenv(ROOT / ".env", override=False)
    if (os.getenv("SCOUT_AUTO_APPROVE_PAYMENTS") or "").strip():
        return ("note: SCOUT_AUTO_APPROVE_PAYMENTS no longer has any effect: payments always ask the person, "
                "in every approval mode.")
    return None


@dataclass
class ApprovalPolicy:
    mode: str = DEFAULT_MODE
    domains: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        check_mode(self.mode)

    @classmethod
    def from_env(cls, mode: str | None = None) -> "ApprovalPolicy":
        """The task's mode when given (a record's), else the SCOUT_APPROVALS default; the domain limit from the
        setting."""
        load_dotenv(ROOT / ".env", override=False)
        return cls(mode=(mode or setting()).strip().lower(),
                   domains=[d.strip().lower() for d in os.getenv("SCOUT_AUTO_APPROVE_DOMAINS", "").split(",") if d.strip()])

    def _domain_ok(self, url: str | None) -> bool:
        if not self.domains:
            return True
        host = (urlparse(url).hostname or "").lower() if url else ""
        return bool(host) and any(host == d or host.endswith("." + d) for d in self.domains)

    def decide(self, action: Action | str, url: str | None = None,
               ask_human: Callable[[str], bool] = lambda summary: False) -> Decision:
        """Classify the action and apply its class's rule for this mode. `url` fills in a URL the action lacks."""
        if isinstance(action, str):
            action = Action(summary=action, url=url)
        elif url is not None and action.url is None:
            action = replace(action, url=url)
        c = classify(action)
        what = c.rule[self.mode]
        if what == ALLOW:
            return Decision(True, f"not needed ({c.name})", None, c.name)
        if what == DENY:
            return Decision(False, "denied: approval mode deny (dry run)", "approval-deny-mode", c.name)
        if what == PERSON:
            ok = bool(ask_human(action.summary))
            return Decision(ok, "human", None if ok else c.gate, c.name)
        if not self._domain_ok(action.url):
            return Decision(False, f"denied: {urlparse(action.url).hostname if action.url else 'unknown site'} is "
                                   "not in SCOUT_AUTO_APPROVE_DOMAINS", "approval-domain", c.name)
        return Decision(True, "auto", None, c.name)
