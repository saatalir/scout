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

    payment       pay, buy, checkout, order, billing, card data, an amount on a button (several languages):
                  the person, in every mode
    identity      a passport, an identity card, a selfie, "verify your identity" (several languages): the
                  person, in every mode
    sign-in       declared by the caller (S3's sign_in, after its own domain check): no approval, in any mode
    no-change     the submit button of a form with an explicit method="get", no script, no password, file or
                  text area, submitting to the page's own host, whose names say nothing like send, delete or
                  confirm: no approval
    irreversible  everything else: approved (auto, within the domain limit), asked (ask) or denied (deny)

Payment and identity must not escape the person because a word was missed, so they are read broadly (every text
of the action, normalised, word tables per language) and asked of every click, submit-like or not
(`needs_person`). No-change must not be reached by default values, so it needs every fact positively.

"The person" means asked on the terminal: with no terminal (an unattended run) it is denied. In deny mode a payment
or identity action is denied without asking. Hard limits that no mode or class lifts: Scout never types passwords
and never gets past CAPTCHAs (AGENTS.md).
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Callable
from urllib.parse import urlparse

from dotenv import load_dotenv

from .config import ROOT

MODES = ("ask", "auto", "deny")
DEFAULT_MODE = "auto"

# -- words --------------------------------------------------------------------------------------------------------
# Every text is normalised before it is matched (`normalise`): camelCase split, _ - / . as spaces, accents folded,
# lower case. So "cardNumber", "card_number", "cc-number", "/api/delete_account" and "Πληρωμή" all read as words.
# The word lists are tables, one entry per language: another wording or language is one line. Entries are regular
# expressions over normalised text (no accents, lower case), matched as whole words.

def normalise(text: str) -> str:
    """Lower case, accents folded, camelCase split, `_ - / .` and other punctuation as spaces (an apostrophe and the
    currency signs are kept)."""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or "")          # cardNumber -> card Number
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)                # APIKey -> API Key
    s = "".join(c for c in unicodedata.normalize("NFD", s) if not unicodedata.combining(c)).lower()
    s = s.replace("’", "'").replace("‘", "'")
    s = re.sub(r"[_\-/.:;,!?()\[\]{}<>|\"*+=#@&%~^\\]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _table(words: dict[str, tuple[str, ...]]) -> re.Pattern:
    return re.compile(r"(?<!\w)(" + "|".join(w for ws in words.values() for w in ws) + r")(?!\w)")


# Payment: in any of the action's texts (summary, the element's names, the form's names and fields).
PAYMENT_WORDS: dict[str, tuple[str, ...]] = {
    "en": (r"pay", r"payments?", r"paying", r"paid", r"pay now", r"purchases?", r"purchasing", r"buy", r"buying",
           r"buy now", r"check ?out", r"paypal", r"pay pal", r"stripe", r"klarna", r"apple pay", r"google pay",
           r"(wire|bank|money) transfer", r"transfer money", r"direct debit", r"security code", r"expiry( date)?",
           r"expiration( date)?", r"billing\w*", r"(credit|debit|bank|payment|gift|prepaid) ?cards?",
           r"cards? ?(number|details|holder|info|expiry|expiration|exp)", r"card ?holder", r"card ?no",
           r"save (my |this |the )?card", r"add (a |new |my )?card", r"cvv\d?", r"cvc\d?", r"csc", r"iban",
           r"donate", r"donation", r"subscribe and pay", r"(place|confirm|submit|complete) (the |your |my )?order",
           r"order now", r"order"),
    "de": (r"bezahlen", r"zahlung\w*", r"zahlen", r"jetzt kaufen", r"kaufen", r"kauf", r"kasse", r"zur kasse",
           r"bestellen", r"bestellung\w*", r"zahlungspflichtig bestellen", r"kreditkarte\w*", r"lastschrift",
           r"uberweisung", r"ueberweisung", r"kartennummer", r"rechnungsadresse"),
    "fr": (r"payer", r"paiement", r"payez", r"acheter", r"achat", r"achetez", r"commander", r"commande",
           r"passer (la )?commande", r"carte (bancaire|de credit)", r"numero de carte", r"regler", r"virement",
           r"prelevement"),
    "es": (r"pagar", r"pago", r"paga", r"comprar", r"compra", r"compre", r"finalizar (la )?compra",
           r"(realizar|tramitar|confirmar) (el )?pedido", r"tarjeta de (credito|debito)", r"numero de tarjeta",
           r"transferencia"),
    "it": (r"pagare", r"pagamento", r"paga", r"acquista", r"acquistare", r"acquisto", r"ordina", r"ordinare",
           r"carta di credito", r"numero (della )?carta", r"bonifico", r"cassa"),
    "el": (r"πληρωμ\w*", r"πληρωσ\w*", r"πληρων\w*", r"αγορα\w*", r"αγορασ\w*", r"παραγγελι\w*", r"ταμειο",
           r"πιστωτικη καρτα", r"αριθμος καρτας"),
    "pt": (r"pagar", r"pagamento", r"comprar", r"compra", r"finalizar compra", r"cartao de (credito|debito)",
           r"numero do cartao", r"encomendar", r"encomenda"),
    "nl": (r"betalen", r"betaling", r"betaal\w*", r"kopen", r"koop nu", r"bestellen", r"bestelling", r"afrekenen",
           r"creditcard", r"kaartnummer"),
}
PAYMENT = _table(PAYMENT_WORDS)
# "order" means something else in these: they are taken out before PAYMENT is matched.
NOT_PAYMENT = re.compile(r"(?<!\w)(sort order|order by|in order to)(?!\w)")
# An autocomplete token for card data (cc-number, cc-exp, cc-csc…), read before normalising.
CARD_TOKEN = re.compile(r"(?<![\w-])cc-[a-z]", re.I)
# A currency amount: read on the summary and the element's names (a button "Confirm €49.00"), not on form fields
# (a price filter in a search form is not a payment).
AMOUNT = re.compile(r"[€$£¥]\s?\d|\d\s?[€$£¥]|(?<!\w)(eur|usd|gbp|chf|jpy|sek|nok|dkk|pln)\s?\d|"
                    r"\d\s?(eur|usd|gbp|chf|jpy|sek|nok|dkk|pln)(?!\w)")

# Identity documents and identity checks.
IDENTITY_WORDS: dict[str, tuple[str, ...]] = {
    "en": (r"passports?", r"passport (number|no)", r"national (id|identity|identification)( number| card)?",
           r"government( issued)? id", r"photo id", r"upload (your |my |a )?id", r"id (card|document|verification|"
           r"check|scan|photo|number)", r"identity (card|document|check|verification)", r"identity verif\w*",
           r"proof of identity", r"verify (your |my )?identity", r"residence permit", r"tax (id|identification)\w*",
           r"biometric\w*", r"driver'?s licen[cs]e", r"drivers licen[cs]e", r"driving licen[cs]e", r"ssn",
           r"social security", r"national insurance", r"selfie", r"kyc"),
    "de": (r"personalausweis\w*", r"reisepass\w*", r"ausweis\w*", r"fuhrerschein", r"fuehrerschein",
           r"identitat\w*", r"aufenthaltstitel", r"steuer ?id", r"steueridentifikationsnummer"),
    "fr": (r"piece d'identite", r"carte d'identite", r"passeport", r"permis de conduire", r"titre de sejour",
           r"verifi\w* (votre |mon )?identite", r"numero fiscal"),
    "es": (r"dni", r"pasaporte", r"documento (de identidad|nacional)", r"carnet de conducir",
           r"permiso de residencia", r"verifica\w* (tu |su )?identidad"),
    "it": (r"carta d'identita", r"passaporto", r"patente di guida", r"codice fiscale", r"permesso di soggiorno",
           r"verifica (la tua |l')?identita"),
    "el": (r"διαβατηρι\w*", r"ταυτοτητ\w*", r"δελτιο ταυτοτητας", r"διπλωμα οδηγησης", r"αφμ"),
    "pt": (r"passaporte", r"documento de identi\w*", r"carteira de identidade", r"bilhete de identidade",
           r"carta de conducao", r"cartao de cidadao"),
    "nl": (r"paspoort", r"identiteitskaart", r"identiteitsbewijs", r"rijbewijs", r"legitimatie\w*", r"bsn"),
}
IDENTITY = _table(IDENTITY_WORDS)

# Words that make a GET form something other than a lookup (checked in the element's and the form's names only,
# never the model's summary, which often says "submit"). Plain "submit" counts: a form whose button says only that
# is not known to change nothing.
CHANGE_WORDS: dict[str, tuple[str, ...]] = {
    "en": (r"send", r"post", r"publish", r"delete", r"remove", r"erase", r"apply", r"submit", r"register",
           r"sign ?up", r"join", r"log ?in", r"sign ?in", r"confirm", r"accept", r"agree", r"approve", r"book",
           r"reserve", r"subscribe", r"unsubscribe", r"cancel", r"save", r"update", r"upload", r"create", r"add",
           r"edit", r"change", r"reset", r"comment", r"reply", r"vote", r"rate", r"review", r"report", r"share",
           r"invite", r"follow", r"claim", r"redeem", r"request", r"contact", r"message", r"transfer", r"order",
           r"pay", r"buy", r"purchase", r"check ?out", r"donate", r"destroy", r"close account", r"deactivate"),
    "de": (r"loschen", r"loeschen", r"losch\w*", r"entfernen", r"senden", r"absenden", r"versenden", r"speichern",
           r"bestatigen", r"bestaetigen", r"anmelden", r"registrieren", r"abonnieren", r"kundigen", r"kuendigen",
           r"hochladen", r"bestellen", r"kaufen", r"zahlen", r"buchen", r"veroffentlichen", r"andern", r"aendern"),
    "fr": (r"supprimer", r"effacer", r"envoyer", r"enregistrer", r"valider", r"confirmer", r"s'inscrire",
           r"inscription", r"publier", r"commander", r"acheter", r"payer", r"reserver", r"modifier", r"annuler"),
    "es": (r"eliminar", r"borrar", r"enviar", r"guardar", r"confirmar", r"registrar\w*", r"publicar", r"comprar",
           r"pagar", r"reservar", r"cancelar", r"modificar", r"suscribir\w*"),
    "it": (r"cancella", r"elimina", r"invia", r"salva", r"conferma", r"registrati", r"pubblica", r"acquista",
           r"paga", r"prenota", r"modifica", r"iscriviti", r"annulla"),
    "el": (r"διαγραφ\w*", r"αποστολ\w*", r"αποθηκευσ\w*", r"επιβεβαιωσ\w*", r"εγγραφ\w*", r"υποβολ\w*",
           r"δημοσιευσ\w*", r"ακυρωσ\w*", r"κρατησ\w*"),
    "pt": (r"excluir", r"apagar", r"enviar", r"salvar", r"guardar", r"confirmar", r"registrar", r"publicar",
           r"comprar", r"cancelar"),
    "nl": (r"verwijderen", r"wissen", r"verzenden", r"versturen", r"opslaan", r"bevestigen", r"registreren",
           r"aanmelden", r"publiceren", r"bestellen", r"annuleren"),
}
CHANGES = _table(CHANGE_WORDS)
URL = re.compile(r"\b(https?://|www\.)\S+", re.I)
# Inputs that never belong to a lookup.
NOT_LOOKUP_INPUTS = ("password", "file", "textarea", "contenteditable")


def payment_text(text: str, *, amounts: bool = False) -> bool:
    """Whether one text speaks of paying (an amount counts only where `amounts` says: a button or a summary)."""
    if CARD_TOKEN.search(text or ""):
        return True
    n = normalise(text)
    return bool(PAYMENT.search(NOT_PAYMENT.sub(" ", n)) or (amounts and AMOUNT.search(n)))


def identity_text(text: str) -> bool:
    return bool(IDENTITY.search(normalise(text)))


def change_text(text: str) -> bool:
    return bool(CHANGES.search(normalise(text)))


def same_host(a: str | None, b: str | None) -> bool:
    """Both http(s) and on exactly the same host (a subdomain is another host)."""
    pa, pb = urlparse(a or ""), urlparse(b or "")
    return (pa.scheme in ("http", "https") and pb.scheme in ("http", "https") and bool(pa.hostname)
            and pa.hostname == pb.hostname)


@dataclass(frozen=True)
class FormFacts:
    """What the caller found out about the form an action submits. None = not known; unknown never makes an
    action `no-change`."""
    method: str | None = None                 # the effective method ATTRIBUTE ("get", "post", "dialog"): the
                                              # submitter's formmethod, else the form's method; None when neither
                                              # attribute is there (the DOM's default "get" does not count)
    search: bool | None = None                # role=search (on it or around it), <search>, or an input type=search
                                              # (reported; it never makes an action change nothing by itself)
    input_types: tuple[str, ...] | None = None  # the types of the form's controls (and "contenteditable")
    names: tuple[str, ...] = ()               # the form's own names: aria-label, name, id, title, its action URL
    fields: tuple[str, ...] = ()              # its fields' labels, names, placeholders, autocomplete (never values)
    scripted: bool | None = None              # inline handlers (onsubmit, onclick), hx-post/put/patch/delete, or a
                                              # javascript: action
    submitter: bool | None = None             # the element is the form's submit button (button type submit or no
                                              # type, input type submit or image)
    action_url: str | None = None             # where it submits: formaction, else the form's action, else the page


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

    def own_texts(self) -> list[str]:
        """The summary and the element's names: where an amount ("Confirm €49.00") makes a payment."""
        return [t for t in (URL.sub(" ", self.summary), *self.names) if t.strip()]


def _payment(a: Action) -> bool:
    own = set(a.own_texts())
    return any(payment_text(t, amounts=t in own) for t in a.texts())


def _identity(a: Action) -> bool:
    return any(identity_text(t) for t in a.texts())


def needs_person(action: Action) -> bool:
    """A payment or an identity document: the person decides, in every mode. The browser and the vision tools ask
    this of every click (not only submits), so such a click always goes through the approval gate."""
    return _payment(action) or _identity(action)


def _sign_in(a: Action) -> bool:
    return a.kind == "sign-in"


def _changes_nothing(a: Action) -> bool:
    """Only positive facts, all of them: the element is the form's submitter; the method attribute says GET; no
    inline or framework script and no javascript: action; the input types are known and none is a password, a
    file, a textarea or an editable area; it submits to the page's own host over http(s); and no name of the element
    or of the form says it sends, deletes, confirms or the like. Anything unknown makes it irreversible."""
    f = a.form
    if f is None or f.input_types is None or f.scripted is not False or f.submitter is not True:
        return False
    if f.method != "get":
        return False
    if any(t in NOT_LOOKUP_INPUTS for t in f.input_types):
        return False
    if not same_host(f.action_url, a.url):
        return False
    return not any(change_text(t) for t in (*a.names, *f.names))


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
        # The domain limit holds for the page and, when known, for where the form submits (a form on an allowed
        # page that posts to another site is that other site's action).
        target = action.form.action_url if action.form else None
        for where in (action.url, *([target] if target else [])):
            if not self._domain_ok(where):
                return Decision(False, f"denied: {urlparse(where).hostname if where else 'unknown site'} is "
                                       "not in SCOUT_AUTO_APPROVE_DOMAINS", "approval-domain", c.name)
        return Decision(True, "auto", None, c.name)
