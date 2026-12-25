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
    unchecked-command  declared by the caller (V2 C3's gate): Return runs a terminal line Scout cannot fully
                  know, on a desktop that is a person's own: the person, in every mode (deny mode denies)
    destructive-command  declared by the caller (V2 C3's gate): Return runs a fully known terminal line that
                  destroys work or stops the machine (DESTRUCTIVE_COMMANDS), on a person's own desktop: as
                  unchecked-command
    sign-in       declared by the caller (S3's sign_in, after its own domain check): no approval, in any mode
    sign-up       declared by the caller (S5's sign_up, after its own checks): like irreversible (auto approves
                  it within the domain limit, ask asks, deny denies)
    no-change     the submit button of a form with an explicit method="get", no script, no password, file or
                  text area, submitting to the page's own origin, whose names and action URL say nothing like
                  send, delete, confirm or log out: no approval
    irreversible  everything else: approved (auto, within the domain limit), asked (ask) or denied (deny)

Payment and identity must not escape the person because a word was missed, so they are read broadly (every text
of the action, normalised, word tables per language) and asked of every click, submit-like or not
(`needs_person`). And the outcome does not rest on the words alone: a page that holds a card field (a `cc-*`
autocomplete, CARD_FIELD_WORDS), an identity-document field (ID_FIELD_WORDS) or a payment provider's frame
(PAYMENT_FRAME_HOSTS) is a payment or identity page (`page_kinds`, R0), and there every click, submit, Enter, Space
or line break but a pure field interaction (`passive`) goes to the person, whatever the element says. No-change
must not be reached by default values, so it needs every fact positively.

"The person" means asked on the terminal: with no terminal (an unattended run) it is denied. In deny mode a payment
or identity action is denied without asking. Hard limits that no mode or class lifts: Scout never types passwords
and never gets past CAPTCHAs (AGENTS.md).
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Any, Callable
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
           r"donate", r"donation", r"subscribe and pay", r"(place|confirm|submit|complete|finali[sz]e) (the |your |my )?order",
           r"order now", r"order", r"cc ?(number|num|no|exp\w*|name|holder|type|csc|cvv|cvc)",
           r"charge (my |this |the )?card", r"(auto|pre) ?pay\w*"),
    "de": (r"bezahl\w*", r"zahlung\w*", r"zahlen", r"jetzt kaufen", r"kaufen", r"kauf", r"kasse", r"zur kasse",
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
    "ru": (r"оплат\w*", r"купить", r"купи", r"покупк\w*", r"оформить заказ", r"заказать", r"номер карты",
           r"(банковск|кредитн|дебетов)\w* карт\w*"),
    # Turkish "ode" alone is no payment word ("ODE solver", "Ode to Joy"): only in phrases
    "tr": (r"odeme\w*", r"(hemen|simdi|guvenle) ode", r"ode ve \w+", r"odeyin", r"sat[iı]n al\w*", r"hemen al",
           r"siparis\w* (ver|tamamla|onayla)\w*",
           r"kredi kart\w*", r"banka kart\w*", r"kart numaras[iı]"),
    "pl": (r"zap[lł]ac\w*", r"p[lł]atnosc\w*", r"kup teraz", r"kupuje", r"zamawiam", r"zamow\w*", r"do kasy",
           r"przelew\w*", r"karta (kredytowa|platnicza|p[lł]atnicza)", r"numer karty"),
}
PAYMENT = _table(PAYMENT_WORDS)
# Languages whose words are not split by spaces (or carry prefixes, as Arabic's al-): plain substrings of the
# normalised text, written as they are (normalised when compiled). Another one is one line.
PAYMENT_PLAIN: dict[str, tuple[str, ...]] = {
    "ja": ("購入", "支払", "支払い", "お支払い", "決済", "注文する", "注文を確定", "レジに進む", "カード番号",
           "クレジットカード", "代金"),
    "zh": ("支付", "付款", "购买", "購買", "结算", "結算", "结账", "結帳", "下单", "下單", "提交订单", "信用卡",
           "银行卡", "卡号", "卡號"),
    "ko": ("결제", "구매", "구입", "주문하기", "카드 번호", "카드번호", "신용카드"),
    "ar": ("ادفع", "الدفع", "دفع", "شراء", "اشتر", "إتمام الطلب", "اتمام الطلب", "بطاقة الائتمان", "رقم البطاقة"),
}
# "order" means something else in these: they are taken out before PAYMENT is matched. "order by" stays a payment
# after a committing verb ("place your order by Friday": `ORDER_VERB_BEFORE`).
NOT_PAYMENT = re.compile(r"(?<!\w)(sort order|order by|in order to"
                         # a sort control: "Order: Best matches. Change the order", "Reverse order", "Order: newest"
                         r"|change the order|reverse order|(?:ascending|descending) order"
                         r"|order (?:best matches(?: change the order)?|most cited|newest|oldest|latest|"
                         r"relevance|date|ascending|descending|asc|desc)$"
                         r")(?!\w)")
ORDER_VERB_BEFORE = re.compile(r"(?<!\w)(place|confirm|submit|complete|finali[sz]e)( (the|your|my))? $")


def _without_other_orders(n: str) -> str:
    """Normalised text with the uses of "order" that are no payment taken out (NOT_PAYMENT)."""
    def drop(m: re.Match) -> str:
        if m.group(0).startswith("order ") and ORDER_VERB_BEFORE.search(n[:m.start()]):
            return m.group(0)
        return " "
    return NOT_PAYMENT.sub(drop, n)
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
           r"proof of identity", r"(confirm|prove|verify) (your |my )?identity", r"residence permit", r"tax (id|identification)\w*",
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
           r"pay", r"buy", r"purchase", r"check ?out", r"donate", r"destroy", r"close account", r"deactivate",
           r"log ?out", r"sign ?out"),
    "de": (r"loschen", r"loeschen", r"losch\w*", r"entfernen", r"senden", r"absenden", r"versenden", r"speichern",
           r"bestatigen", r"bestaetigen", r"anmelden", r"registrieren", r"abonnieren", r"kundigen", r"kuendigen",
           r"hochladen", r"bestellen", r"kaufen", r"zahlen", r"buchen", r"veroffentlichen", r"andern", r"aendern",
           r"abmelden"),
    "fr": (r"supprimer", r"effacer", r"envoyer", r"enregistrer", r"valider", r"confirmer", r"s'inscrire",
           r"inscription", r"publier", r"commander", r"acheter", r"payer", r"reserver", r"modifier", r"annuler",
           r"deconnexion", r"se deconnecter"),
    "es": (r"eliminar", r"borrar", r"enviar", r"guardar", r"confirmar", r"registrar\w*", r"publicar", r"comprar",
           r"pagar", r"reservar", r"cancelar", r"modificar", r"suscribir\w*", r"cerrar sesion"),
    "it": (r"cancella", r"elimina", r"invia", r"salva", r"conferma", r"registrati", r"pubblica", r"acquista",
           r"paga", r"prenota", r"modifica", r"iscriviti", r"annulla", r"esci"),
    "el": (r"διαγραφ\w*", r"αποστολ\w*", r"αποθηκευσ\w*", r"επιβεβαιωσ\w*", r"εγγραφ\w*", r"υποβολ\w*",
           r"δημοσιευσ\w*", r"ακυρωσ\w*", r"κρατησ\w*", r"αποσυνδεσ\w*"),
    "pt": (r"excluir", r"apagar", r"enviar", r"salvar", r"guardar", r"confirmar", r"registrar", r"publicar",
           r"comprar", r"cancelar"),
    "nl": (r"verwijderen", r"wissen", r"verzenden", r"versturen", r"opslaan", r"bevestigen", r"registreren",
           r"aanmelden", r"publiceren", r"bestellen", r"annuleren"),
}
CHANGES = _table(CHANGE_WORDS)
URL = re.compile(r"\b(https?://|www\.)\S+", re.I)
# Inputs that never belong to a lookup.
NOT_LOOKUP_INPUTS = ("password", "file", "textarea", "contenteditable")

# -- a payment or identity PAGE (R0) ------------------------------------------------------------------------------
# The structural backstop: the words above may miss a button's wording, but a page that holds a card field, an
# identity-document field or a payment provider's frame is a payment or identity page, and on such a page every
# click, submit, Enter, Space or line break that is not a pure field interaction goes to the person. The page's JS
# (`PAGE_JS` in scout/browser/agent_tools.py) lists every control of the document (all forms, outside forms too, no
# cap) by its own names (never a value) and every frame's host; `page_kinds` decides here.

# A card field: its own names (name, id, label, placeholder, aria-label; normalised) match one of these.
CARD_FIELD_WORDS: dict[str, tuple[str, ...]] = {
    "en": (r"cards? ?(number|num|no|nr)", r"cc ?(number|num|no|exp\w*|name|holder|type|csc|cvv|cvc)", r"cvv\d?",
           r"cvc\d?", r"csc", r"security code", r"card ?(security|verification|validation) ?(code|value|number)?",
           r"expiry( date| month| year)?", r"expiration( date| month| year)?", r"exp (date|month|year)",
           r"valid (thru|through|until)", r"iban", r"card ?holder( name)?", r"name on (the )?card", r"credit ?card",
           r"debit ?card"),
    "de": (r"kartennummer", r"karteninhaber\w*", r"kreditkarte\w*", r"pruefnummer", r"prufnummer", r"ablaufdatum",
           r"gultig bis", r"gueltig bis"),
    "fr": (r"numero de (la )?carte", r"titulaire de (la )?carte", r"date d'expiration", r"cryptogramme"),
    "es": (r"numero de (la )?tarjeta", r"titular de (la )?tarjeta", r"fecha de (caducidad|vencimiento)"),
    "it": (r"numero (della )?carta", r"titolare (della )?carta", r"data di scadenza"),
    "el": (r"αριθμος καρτας", r"κατοχος καρτας", r"ημερομηνια ληξης"),
    "pt": (r"numero do cartao", r"titular do cartao", r"data de validade"),
    "nl": (r"kaartnummer", r"kaarthouder", r"vervaldatum"),
    "ru": (r"номер (банковской |кредитной )?карты", r"(владелец|держатель) карты", r"срок действия( карты)?",
           r"код безопасности"),
    "tr": (r"kart numaras[iı]", r"kart sahibi\w*", r"son kullanma tarihi", r"guvenlik kodu"),
    "pl": (r"numer karty", r"data waznosci", r"(posiadacz|w[lł]asciciel) karty", r"kod zabezpieczaj[aą]cy"),
}
CARD_FIELD = _table(CARD_FIELD_WORDS)
# Card fields in languages whose words are not split by spaces: plain substrings of the normalised name.
CARD_FIELD_PLAIN: dict[str, tuple[str, ...]] = {
    "ja": ("カード番号", "クレジットカード番号", "有効期限", "セキュリティコード", "カード名義"),
    "zh": ("卡号", "卡號", "信用卡号", "有效期", "安全码", "安全碼", "持卡人"),
    "ko": ("카드 번호", "카드번호", "유효기간", "보안코드", "카드 소유자"),
    "ar": ("رقم البطاقة", "تاريخ الانتهاء", "رمز الأمان", "حامل البطاقة"),
}
# An identity-document field: on its own enough. A bare "document number" is not one (a patent, an invoice, a
# court file have document numbers too): the document must be named as an identity document (W1).
ID_FIELD_WORDS: dict[str, tuple[str, ...]] = {
    "en": (r"passport( number| no| nr| expiry| issue\w*)?", r"(id|identity|identification) (card )?(number|no|nr)",
           r"national (id|identity|identification)\w*( number| no)?", r"ssn",
           r"social security( number| no)?", r"national insurance( number| no)?", r"tax (id|identification)\w*",
           r"driver'?s? licen[cs]e( number| no)?", r"driving licen[cs]e( number| no)?", r"id document", r"id card",
           r"identity (card|document)", r"selfie", r"kyc"),
    "de": (r"personalausweis\w*", r"ausweisnummer", r"ausweis\w*", r"reisepass\w*", r"passnummer",
           r"steuer ?id", r"steueridentifikationsnummer", r"fuhrerschein\w*", r"fuehrerschein\w*"),
    "fr": (r"numero de passeport", r"passeport", r"carte d'identite", r"piece d'identite", r"numero fiscal",
           r"permis de conduire"),
    "es": (r"dni", r"pasaporte", r"documento (de identidad|nacional)",
           r"carnet de conducir"),
    "it": (r"passaporto", r"carta d'identita", r"codice fiscale", r"patente di guida",
           r"documento (d'identita|di identita)"),
    "el": (r"διαβατηρι\w*", r"αριθμος ταυτοτητας", r"ταυτοτητ\w*", r"αφμ", r"αμκα"),
    "pt": (r"passaporte", r"documento de identi\w*", r"cartao de cidadao", r"bilhete de identidade", r"cpf"),
    "nl": (r"paspoort\w*", r"identiteitskaart", r"identiteitsbewijs", r"bsn", r"rijbewijs\w*"),
    "ru": (r"номер паспорта", r"паспорт\w*", r"снилс", r"водительск\w* удостоверени\w*"),
    "tr": (r"t ?c kimlik\w*( no| numaras[iı])?", r"kimlik (no|numaras[iı]|kart[iı])", r"pasaport\w*", r"ehliyet\w*"),
    "pl": (r"pesel", r"numer dowodu( osobistego)?", r"dow[oó]d osobisty", r"paszport\w*", r"prawo jazdy"),
}
ID_FIELD = _table(ID_FIELD_WORDS)
ID_FIELD_PLAIN: dict[str, tuple[str, ...]] = {
    "ja": ("パスポート番号", "旅券番号", "マイナンバー", "個人番号", "運転免許証", "免許証番号"),
    "zh": ("身份证", "身份證", "护照号", "護照號", "驾驶证", "駕駛證"),
    "ko": ("주민등록번호", "여권 번호", "여권번호", "운전면허"),
    "ar": ("رقم جواز السفر", "جواز السفر", "رقم الهوية", "الهوية الوطنية", "رخصة القيادة"),
}
_CARD_PLAIN = tuple(normalise(w) for ws in CARD_FIELD_PLAIN.values() for w in ws)
_ID_PLAIN = tuple(normalise(w) for ws in ID_FIELD_PLAIN.values() for w in ws)
# A date of birth counts only beside a field that names an identity document (ID_HINT: a bare "document" is enough
# there); a photo, scan or file upload only with an explicit identity word in its own names (ID_DOC_HINT: "Upload
# document" is no identity upload, "Upload your passport" is).
BIRTH_FIELD = re.compile(r"(?<!\w)(date of birth|birth ?date|dob|bday|birthday|geburtsdatum|date de naissance|"
                         r"fecha de nacimiento|data di nascita|ημερομηνια γεννησης|data de nascimento|"
                         r"geboortedatum)(?!\w)")
ID_DOC_WORDS: dict[str, tuple[str, ...]] = {
    "en": (r"identity", r"identification", r"passports?", r"(your|my|photo|national|government) id",
           r"id (card|document|number|no|nr)", r"driver'?s? licen[cs]e", r"driving licen[cs]e", r"selfie"),
    "de": (r"ausweis\w*", r"personalausweis\w*", r"reisepass\w*", r"identitat\w*", r"fuhrerschein\w*"),
    "fr": (r"identite", r"passeport", r"carte d'identite", r"piece d'identite", r"permis de conduire"),
    "es": (r"identidad", r"pasaporte", r"dni", r"documento (de identidad|nacional)"),
    "it": (r"identita", r"passaporto", r"carta d'identita", r"patente di guida"),
    "el": (r"ταυτοτητα\w*", r"διαβατηριο\w*"),
    "pt": (r"identidade", r"passaporte", r"cartao de cidadao"),
    "nl": (r"paspoort\w*", r"identiteitskaart", r"identiteitsbewijs", r"rijbewijs\w*"),
}
ID_DOC_HINT = _table(ID_DOC_WORDS)
ID_HINT = re.compile(ID_DOC_HINT.pattern + r"|(?<!\w)(document|documento|(an?|the) id)(?!\w)")
PHOTO_FIELD = re.compile(r"(?<!\w)(photo|picture|image|scan|upload|foto|bild|imagen|immagine|φωτογραφια)(?!\w)")
# Payment providers whose embedded frame takes card data: a frame from one of these hosts (or a subdomain) makes the
# page a payment page. One entry per provider (its domains); another provider is one line.
PAYMENT_FRAME_HOSTS: dict[str, tuple[str, ...]] = {
    "stripe": ("stripe.com", "stripe.network"),
    "paypal": ("paypal.com", "paypalobjects.com"),
    "adyen": ("adyen.com", "adyenpayments.com"),
    "braintree": ("braintreegateway.com", "braintree-api.com"),
    "square": ("squareup.com", "squarecdn.com"),
    "klarna": ("klarna.com", "klarnacdn.net", "klarnaservices.com"),
    "checkout.com": ("checkout.com",),
    "mollie": ("mollie.com",),
}


def payment_frame(host: str | None) -> bool:
    """Whether a frame's host belongs to a payment provider in PAYMENT_FRAME_HOSTS (the domain or a subdomain)."""
    h = (host or "").strip().lower().rstrip(".")
    return bool(h) and any(h == d or h.endswith("." + d) for ds in PAYMENT_FRAME_HOSTS.values() for d in ds)


def page_kinds(facts: Any) -> tuple[bool | None, bool | None]:
    """(payment page, identity page) from what PAGE_JS read: `controls` (each a dict of `autocomplete`, `type` and
    `names`, the control's own names, never its value) and `frames` (hosts: the JS's and the browser's own frame
    list, S2). (None, None) when the page could not be read: unknown, and then only the words decide; with the
    controls unknown, a payment provider's frame still makes a payment page."""
    if not isinstance(facts, dict):
        return None, None
    frame = any(payment_frame(str(h)) for h in facts.get("frames") or ())
    if not isinstance(facts.get("controls"), list):           # controls unknown: a payment frame still counts
        return (True if frame else None), None
    payment = identity = False
    birth = id_hint = False
    for c in facts["controls"]:
        if not isinstance(c, dict):
            continue
        auto = str(c.get("autocomplete") or "").strip().lower()
        names = [normalise(str(n)) for n in c.get("names") or () if str(n or "").strip()]
        if any(tok.startswith("cc-") for tok in auto.split()) or any(
                CARD_FIELD.search(n) or any(w in n for w in _CARD_PLAIN) for n in names):
            payment = True
        if any(ID_FIELD.search(n) or any(w in n for w in _ID_PLAIN) for n in names):
            identity = True
        if auto.split()[-1:] == ["bday"] or any(BIRTH_FIELD.search(n) for n in names):
            birth = True
        if any(ID_HINT.search(n) for n in names):
            id_hint = True
        if any(ID_DOC_HINT.search(n) for n in names):
            kind = str(c.get("type") or "").lower()
            if kind == "file" or any(PHOTO_FIELD.search(n) for n in names):
                identity = True                         # a photo or scan of an identity document
    if birth and id_hint:
        identity = True
    return payment or frame, identity


# A form field's own name "order" (a sort control: <select name="order">, orderby, sort_order) says nothing about
# paying; "order" with a committing verb or "now" still does. Applied to field descriptors only, never to the
# summary, the element's names or the form's names and action URL.
BARE_ORDER = re.compile(r"(?<!\w)(?<!place )(?<!confirm )(?<!submit )(?<!complete )(?<!finalise )(?<!finalize )"
                        r"(?<!the )(?<!your )(?<!my )orders?(?! now)(?!\w)")


def payment_text(text: str, *, amounts: bool = False, field: bool = False) -> bool:
    """Whether one text speaks of paying (an amount counts only where `amounts` says: a button or a summary; a bare
    "order" does not count in a form field's own descriptor, `field`)."""
    if CARD_TOKEN.search(text or ""):
        return True
    # Judge the quoted label independently so the trailing page URL cannot extend a sort label.
    click = re.fullmatch(r'Click ["“]([^"”]+)["”] on (.+)', text or "", re.S)
    if click:
        return any(payment_text(part, amounts=amounts, field=field) for part in click.groups())
    n = _without_other_orders(normalise(text))
    if field:
        n = BARE_ORDER.sub(" ", n)
    return bool(PAYMENT.search(n) or any(w in n for w in _PAYMENT_PLAIN)
                or (amounts and AMOUNT.search(normalise(text))))


def identity_text(text: str) -> bool:
    return bool(IDENTITY.search(normalise(text)))


def change_text(text: str) -> bool:
    return bool(CHANGES.search(normalise(text)))


def _origin(url: str | None) -> tuple[str, str, int] | None:
    """(scheme, host, effective port) of an http(s) URL; None for anything else or a URL that cannot be read."""
    try:
        p = urlparse(url or "")
        port = p.port or {"http": 80, "https": 443}.get(p.scheme)
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    return p.scheme, p.hostname.lower(), port


def same_origin(a: str | None, b: str | None) -> bool:
    """Both http(s) with the same scheme, exactly the same host (a subdomain is another host) and the same port."""
    oa = _origin(a)
    return oa is not None and oa == _origin(b)


# In a query string, "order" sorts (order=asc, orderby=date, sort_order=desc): it is no change word there (W2). In
# the path (/order, /orders/confirm) it still is.
QUERY_NOT_CHANGE = re.compile(r"(?<!\w)(?<!place )order(?!\w)")


def url_words(url: str | None) -> str:
    """The path and query of a URL, as text the word tables can read (the host is left out; in the query, the
    words of QUERY_NOT_CHANGE are left out)."""
    try:
        p = urlparse(url or "")
    except ValueError:
        return url or ""
    return f"{p.path} {QUERY_NOT_CHANGE.sub(' ', normalise(p.query))}"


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
    scripted: bool | None = None              # handlers on the form or the element (inline onsubmit/onclick, or set
                                              # as DOM properties), hx-post/put/patch/delete, or a javascript: action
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
    page_payment: bool | None = None          # R0: the page holds a card field or a payment provider's frame
    page_identity: bool | None = None         # R0: the page holds an identity-document field

    def texts(self) -> list[str]:
        """Every text of the action: what payment and identity are read from. A page address in the summary is
        left out (a search box on a page named /checkout is not a payment); the form's action URL is kept."""
        f = self.form or FormFacts()
        return [t for t in (URL.sub(" ", self.summary), *self.names, *f.names, *f.fields) if t.strip()]

    def own_texts(self) -> list[str]:
        """The summary and the element's names: where an amount ("Confirm €49.00") makes a payment."""
        return [t for t in (URL.sub(" ", self.summary), *self.names) if t.strip()]


def page_action(action: Action, facts: Any) -> Action:
    """The action with what PAGE_JS read of its page (R0): whether it is a payment or an identity page."""
    payment, identity = page_kinds(facts)
    return replace(action, page_payment=payment, page_identity=identity)


def passive(action: Action) -> Action:
    """A pure field interaction (typing into a text box, choosing in a select, ticking a box that carries no script of
    its own): judged by the field's own names only, not by its form's or its page's (ticking "Mushrooms" in an order
    form commits nothing; "I authorise the payment" still asks)."""
    return replace(action, form=None, page_payment=None, page_identity=None)


def _payment(a: Action) -> bool:
    if a.page_payment:
        return True
    own = set(a.own_texts())
    fields = set((a.form or FormFacts()).fields) - own - set((a.form or FormFacts()).names)
    return any(payment_text(t, amounts=t in own, field=t in fields) for t in a.texts())


_PAYMENT_PLAIN = tuple(normalise(w) for ws in PAYMENT_PLAIN.values() for w in ws)


def _identity(a: Action) -> bool:
    return bool(a.page_identity) or any(identity_text(t) for t in a.texts())


def needs_person(action: Action) -> bool:
    """A payment or an identity document: the person decides, in every mode. The browser and the vision tools ask
    this of every click (not only submits), so such a click always goes through the approval gate. On a payment or
    identity page (R0) that is every action but a pure field interaction, whatever the element's words: the callers
    pass `passive(action)` for those."""
    return _payment(action) or _identity(action)


def _unchecked_command(a: Action) -> bool:
    return a.kind == "unchecked-command"


def _destructive_command(a: Action) -> bool:
    return a.kind == "destructive-command"


def _risk_unclear(a: Action) -> bool:
    """V2 C7: the risk question about a press on a control whose name says nothing could not be answered (a
    malformed answer or a model that failed): the person decides, never Scout."""
    return a.kind == "risk-unclear"


def _sign_in(a: Action) -> bool:
    return a.kind == "sign-in"


def _sign_up(a: Action) -> bool:
    return a.kind == "sign-up"


def _changes_nothing(a: Action) -> bool:
    """Only positive facts, all of them: the element is the form's submitter; the method attribute says GET; no
    inline, DOM-property or framework script and no javascript: action; the input types are known and none is a
    password, a file, a textarea or an editable area; it submits to the page's own origin (scheme, host and port);
    and no name of the element or of the form, and nothing in the action URL's path and query, says it sends,
    deletes, confirms, logs out or the like. Anything unknown makes it irreversible."""
    f = a.form
    if f is None or f.input_types is None or f.scripted is not False or f.submitter is not True:
        return False
    if f.method != "get":
        return False
    if any(t in NOT_LOOKUP_INPUTS for t in f.input_types):
        return False
    if not same_origin(f.action_url, a.url):
        return False
    return not any(change_text(t) for t in (*a.names, *f.names, url_words(f.action_url)))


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
    ActionClass("unchecked-command", _unchecked_command, {"auto": PERSON, "ask": PERSON, "deny": DENY}),
    ActionClass("destructive-command", _destructive_command, {"auto": PERSON, "ask": PERSON, "deny": DENY}),
    ActionClass("risk-unclear", _risk_unclear, {"auto": PERSON, "ask": PERSON, "deny": DENY}),
    ActionClass("sign-in", _sign_in, {"auto": ALLOW, "ask": ALLOW, "deny": ALLOW}),
    ActionClass("sign-up", _sign_up, {"auto": AUTO, "ask": PERSON, "deny": DENY}),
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
