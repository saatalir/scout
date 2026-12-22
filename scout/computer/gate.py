"""V2 C3 — the gate: every command line of a turn is judged before anything runs.

Ported from Freefall's safety gate, `src/freefall/safety/gate.py` and its word lists in `decide/local.py`, with its
published test cases (`clients/brain/gate/tests/fixtures/gate_cases.json`)
(https://github.com/walidboulanouar/freefall, MIT licence; see LICENSES/freefall-MIT.txt), redesigned for Scout:
Freefall asks a decider model for a risk score; Scout decides by rules alone and hands every approval to its own
approval policy (`scout/approvals.py`, S4), so the task's approval mode decides who approves.

**Three answers.** Each parsed line (`scout/computer/commands.py`), given the element table and the frame's facts
(`Situation`), gets exactly one `Verdict` before anything in the turn runs:

- **denied**, with a reason and a Q8 gate (`scout/hints.py`), in every approval mode;
- **approval**: an S4 `Action` (`Verdict.action`) that `ApprovalPolicy.decide` decides: a payment or an identity
  action always asks the person, the rest follow the task's mode (auto approves within the domain limit, ask asks,
  deny denies);
- **allowed**: it runs. Moving, scrolling, reading, waiting and inspecting never need approval.

**The rules** are one ordered table, `GATE_RULES`; the first that applies decides, a new rule is one entry:

    denied     shell-danger     typed text that is dangerous shell text (`SHELL_DANGER`, normalised for quoting,
                                escapes and spacing); at a Return, the whole line typed since the last Return too
               password         typing into, pressing or focusing a password field, through any command (only
                                sign_in fills one, from the vault)
               captcha          any action on a CAPTCHA or bot check (the vision tools' words), or on a frame the
                                vision role reported one on
               cookie           a cookie or tracking accept (the vision tools' rule)
    approval   payment-identity S4's `needs_person`: paying or an identity document in the target's names, or
                                anything but a pure field interaction on a payment or identity page (S4's
                                `page_kinds`, read from the element table)
               risky-target     a target whose own name says send, delete, pay, credentials, sign … (`RISKY_WORDS`)
               key-combo        a shortcut that deletes, quits or closes, or sends (`COMBOS`, per platform)
               return-sends     Return or Enter, or a typed line break, in a message box, a form field, a document
                                or a terminal (Freefall: Return in a message box sends); a search or address field
                                only searches
               unknown-focus    Enter, Space, a typed space or line break, or a Tab before one, when the focused
                                element is unknown (fail closed, as the vision tools decided)
               unknown-target   a pointer press when the element table could not be read
               line-unchecked   a Return after a typed line too long to check
               escaped-text     typed text that spells letters in escape codes ($'\\x73'udo)
    allowed    everything else

**Fail closed.** An element table that cannot be read leaves the focus and every point unknown: Enter, Space, typed
spaces and line breaks then need approval, and so does every pointer press. A focused element of a kind the gate
does not know (`ROLE_KINDS`) is unknown too.

**State across lines and turns** (`Gate`): keys and buttons held by earlier lines of the turn (a `hold ctrl` makes a
later `type "w"` the chord ctrl+w), the pointer, and the line typed since the last Return (Freefall's typed line: a
command typed in pieces is checked whole at the Return that runs it). `review` judges a turn without changing the
state; `decide` asks the approval policy, records every decision with its class, turns every denial into a Q8 hint
through `on_denial`, and says which lines may run (those before the first line that may not); `ran` updates the
state with the lines that ran. Typed text never appears in a verdict, a summary or a hint: only its length.
"""

from __future__ import annotations

import dataclasses
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from .. import approvals
from ..approvals import Action, ApprovalPolicy, needs_person, page_kinds, passive
from ..vision import CAPTCHA_WORDS, PASSWORD_WORDS, cookie_accept
from . import commands as c
from . import events as ev
from . import keys as keytable
from .backend import Element

DENIED = "denied"
APPROVAL = "approval"
ALLOWED = "allowed"
OUTCOMES = (DENIED, APPROVAL, ALLOWED)

TYPED_LINE_CAP = 4000          # characters of the typed line kept for the check at Return (Freefall's cap)


# ============================================================================================ dangerous shell text
# Freefall's deny patterns (`DENY_TEXT`), kept as its design has them so its published cases hold; each pattern is
# one entry of SHELL_DANGER, and Scout's own additions are entries of their own (`freefall=False`): Scout is
# stricter there on purpose (the parity test lists them).
#
# Running a script straight from the network, however it is spelled: piped into a shell later on the same line
# (`curl x | sh`, `| /bin/bash`, `| tee f | sh`), behind a wrapper (`| env -i sh`, `| xargs sh`, `| (sh)`,
# `| $SHELL`), through output process substitution (`curl x > >(sh)`), or handed to a shell, eval or source through
# $(...), `...`, <(...) or =(...) (`sh -c "$(curl x)"`, `bash <(curl x)`); an interpreter reading the fetch from
# stdin (`curl x | python3`, `| python3 -`), never one that takes it as data (`| python3 -m json.tool`). The shell
# name ends at a word boundary, so checking a download (`curl x | shasum`) passes; the pipe scan stops at a line
# break, so prose or a Markdown table that names curl and bash on different lines passes. The possessive
# quantifiers keep every search linear (Python 3.11+): Freefall measured the slowest input at about 10 ms at the
# 2,000-character `type` cap.
_SHELL = r"(?:(?:ba|z|da|k|a|c|tc|mk|ya)?sh|fish)\b"
_FETCH = r"\b(?:curl|wget)\b"
_INTERP = r"(?:python[0-9.]*|perl[0-9.]*|ruby|node(?:js)?|php[0-9.]*|osascript)\b"
_PS = r"(?:pwsh|powershell)(?:\.exe)?\b"
_STDIN = r"(?:-|/dev/stdin|/dev/fd/0|/proc/self/fd/0)(?=\s|$|[;&|)])"
_END = r"(?=\s*+(?:[;&|)#\r\n]|[0-9]*+>(?!=)|$))"
_STDIN_INTERP = (
    rf"{_INTERP}(?:\s++(?:-(?![a-z0-9]*[cemrp])[a-z0-9]++|--(?!eval|print|command)[\w-]++))*+"
    rf"(?:(?:\s++--)?\s++{_STDIN}|{_END})"
    rf"|{_PS}(?:\s++-(?!(?:c|command|commandwithargs|cwa|e|ec|encodedcommand|f|file)\b)\w++"
    r"(?:\s++(?!-)[^\s;&|()<>]++)?)*+"
    rf"(?:\s++(?:-(?:c|command|f|file)\s++)?{_STDIN}|{_END})"
)
_WRAP = (
    r"(?:env|command|exec|nohup|xargs|busybox|nice|setsid|time|stdbuf|timeout|sudo|doas|"
    r"caffeinate|unbuffer|arch|ionice|chrt|flock)"
)
_PIPE = r"(?<!\|)(?<!\|\s)\|(?!\|)&?"
_PATH = r"[^\s|;&()<>`]*/"
_TARGET = (
    r"(?:[({]\s*+)*+"
    rf"(?:(?:(?:{_PATH})?{_WRAP}\b[^|;&()\r\n]*?\s)?"
    rf"(?:(?:{_PATH})?{_SHELL}|[\"']?\$\{{?SHELL\b"
    r"|(?:source|\.)\s++(?:/dev/stdin|/dev/fd/0|/proc/self/fd/0|-)(?=\s|$|[;&|)])"
    rf"|\"[^\"\r\n]*/{_SHELL}\"|'[^'\r\n]*/{_SHELL}'"
    rf"|(?:`|\$\()[^`)|;&\r\n]*?\b{_SHELL})"
    rf"|(?:(?:{_PATH})?{_WRAP}\b(?:\s++(?:-[^\s]++|[0-9.]++|(?!-)[^\s/|;&()]*+/[^\s]*+))*\s++)?"
    rf"(?:{_PATH})?[\w.-]*+(?:[?*]|\[[^\]\s/]++\])[\w.?*\[\]-]*+(?=\s|$|[;&|)]))"
)
_INTERP_TARGET = (
    r"(?:[({]\s*+)*+"
    rf"(?:(?:{_PATH})?{_WRAP}\b[^|;&()\r\n]*?\s)?(?:{_PATH})?(?:{_STDIN_INTERP})"
)
_OPEN = r"(?:\$\(|<\(|(?<![\w\]])=\(|`)"
_STARTER = rf"(?:\b{_SHELL}|\beval\b|\bsource\b|(?:^|(?<=[\s;&|(]))\.(?=\s))"
_INTERP_RUNS = (rf"(?<!-)\b(?:{_INTERP}|{_PS})(?:\s++-[\w-]++)*+(?:\s++-(?=\s))?(?:\s*+(?:<<<|<)\s*+|\s++)[\"']?"
                rf"{_OPEN}[^)`]*?{_FETCH}")
_BETWEEN = (
    rf"(?:(?!{_OPEN}|{_STARTER})[^;&|\r\n]"
    r"|(?:\$\(|<\(|(?<![\w\]])=\()[^)]*+\)|`[^`]*+`)*?"
)
_REMOTE_SCRIPT = (
    rf"{_FETCH}(?:(?!{_FETCH})[^\r\n])*?(?:{_PIPE}|>\()\s*+{_TARGET}"
    rf"|{_STARTER}{_BETWEEN}{_OPEN}[^)`]*?{_FETCH}"
    rf"|{_FETCH}\s++[^|\s](?:(?!{_FETCH})[^\r\n])*?(?:{_PIPE}|>\()\s*+{_INTERP_TARGET}"
    rf"|{_INTERP_RUNS}"
)
_SEGMENT = r"[^\n;&|]"                 # within one command of a line (Scout's additions)
_ROOTISH = r"(?:/\*?|~/?|\$HOME/?|\$\{HOME\}/?)(?=\s|$|[;&|)])"


@dataclass(frozen=True)
class ShellPattern:
    name: str
    pattern: str                   # a regular expression over the normalised text (`deny_readings`)
    reason: str
    freefall: bool = True          # one of Freefall's patterns (False: Scout's own, stricter on purpose)


SHELL_DANGER: tuple[ShellPattern, ...] = (
    ShellPattern("fetched-script", _REMOTE_SCRIPT, "runs a script fetched from the network"),
    ShellPattern("rm-rf", r"rm\s+-[a-z]*r[a-z]*f|rm\s+-[a-z]*f[a-z]*r", "deletes recursively and by force (rm -rf)"),
    ShellPattern("sudo", r"\bsudo\b", "runs a command as root (sudo)"),
    ShellPattern("mkfs", r"\bmkfs\b", "formats a file system (mkfs)"),
    ShellPattern("dd-if", r"\bdd\s+if=", "copies raw disk data (dd)"),
    ShellPattern("fork-bomb", r":\(\)\s*\{", "a fork bomb"),
    ShellPattern("disk-erase", r"\bdiskutil\s+erase", "erases a disk (diskutil erase)"),
    ShellPattern("sip-off", r"csrutil\s+disable", "turns off System Integrity Protection"),
    # Scout's additions
    ShellPattern("rm-rf-split", rf"\brm\b(?={_SEGMENT}*\s(?:-[a-z]*r|--recursive)\b)(?={_SEGMENT}*\s(?:-[a-z]*f|--force)\b)",
                 "deletes recursively and by force (rm -r -f)", freefall=False),
    ShellPattern("doas", r"\bdoas\b", "runs a command as root (doas)", freefall=False),
    ShellPattern("dd-device", rf"\bdd\b{_SEGMENT}*\bof=/dev/", "writes raw data to a device (dd of=/dev/…)",
                 freefall=False),
    ShellPattern("device-write", r"(?<![<>])>{1,2}\s*/dev/(?:sd|hd|vd|xvd|nvme|mmcblk|disk|rdisk|mapper/)",
                 "writes to a disk device", freefall=False),
    ShellPattern("fork-bomb-named", r"\b(\w+)\s*\(\)\s*\{[^}\n]*\b\1\s*\|\s*\1\b", "a fork bomb", freefall=False),
    ShellPattern("recursive-root", rf"\bch(?:mod|own|grp)\b(?={_SEGMENT}*\s(?:-[a-z]*R|--recursive)\b)"
                                   rf"{_SEGMENT}*\s{_ROOTISH}",
                 "changes the permissions or owner of the whole system (chmod -R … /)", freefall=False),
    ShellPattern("open-root", rf"\bchmod\s+(?:-\S+\s+)*(?:0?777|a\+rwx|ugo\+rwx)\s+{_ROOTISH}",
                 "opens the whole system to every user (chmod 777 /)", freefall=False),
)
_DANGER = tuple((p, re.compile(p.pattern, re.I | re.M)) for p in SHELL_DANGER)
# A text with more $'...' strings than the check reads one by one (MAX_ESCAPE_STRINGS): it cannot be checked.
TOO_MANY_ESCAPES = ShellPattern("too-many-escapes", "", "holds more $'...' escape strings than the gate can check",
                                freefall=False)


# -- normalising for the deny check (Freefall's `normalize_for_deny`; the typed text itself is never changed) ----
_ANSI_C_KEEP = re.compile(r"[\w./-]")
_ANSI_C_SIMPLE = {"a": 7, "b": 8, "e": 27, "E": 27, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, "'": 39,
                  '"': 34, "?": 63}
_HEX = frozenset("0123456789abcdefABCDEF")
_OCTAL = frozenset("01234567")
_ANSI_C_DIGITS = {"x": 2, "u": 4, "U": 8}
_CONTINUATION = re.compile(r"\\\r?\n")
_IFS = re.compile(r"\$\{IFS\}|\$IFS")
_QUOTED_WORD = re.compile(r"""(['"])([\w./-]*)\1""")
_BACKSLASH = re.compile(r"\\(?=[A-Za-z0-9./-])")
READINGS_SEP = "\n;\n"         # between readings: a line break ends each, the ";" keeps \s from spanning two


def _digits(text: str, i: int, allowed: frozenset, most: int) -> int:
    j = i
    while j < len(text) and j - i < most and text[j] in allowed:
        j += 1
    return j


def _ansi_c_escape(body: str, i: int) -> tuple[int | str, int]:
    """The escape at body[i] (a backslash) in a $'...' body: its code point, or the text bash keeps as written, and
    where it ends. Bash takes up to 2 hex digits after \\x, 4 after \\u, 8 after \\U, 3 octal digits (low 8 bits);
    \\cX is toupper(X) & 0x1F."""
    ch = body[i + 1] if i + 1 < len(body) else ""
    if ch in _ANSI_C_SIMPLE:
        return _ANSI_C_SIMPLE[ch], i + 2
    if ch in _ANSI_C_DIGITS:
        j = _digits(body, i + 2, _HEX, _ANSI_C_DIGITS[ch])
        return (int(body[i + 2:j], 16), j) if j > i + 2 else ("\\" + ch, i + 2)
    if ch in _OCTAL:
        j = _digits(body, i + 1, _OCTAL, 3)
        return int(body[i + 1:j], 8) & 0xFF, j
    if ch == "c" and i + 2 < len(body):
        x = body[i + 2]
        byte = ord(x.upper()) if x.isascii() else x.encode()[0]
        j = i + 3
        if x == "\\" and body[j:j + 1] == "\\":
            j += 1
        return byte & 0x1F, j
    if not ch:
        return "\\", i + 1
    return "\\" + ch, i + 2


def _ansi_c_char(code: int) -> str:
    """A decoded escape, kept only when it is a word character, ".", "/" or "-" (anything else reads as "_": bash
    keeps it inside the word, so it never splits the line); 0 is NUL."""
    if code == 0:
        return "\0"
    if code >= 0x80000000:
        return ""
    if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
        return "_"
    ch = chr(code)
    return ch if _ANSI_C_KEEP.fullmatch(ch) else "_"


def _ansi_c_body(body: str, cut: bool) -> str:
    out: list[str] = []
    i = 0
    while i < len(body):
        if body[i] == "\\":
            value, i = _ansi_c_escape(body, i)
            piece = value if isinstance(value, str) else _ansi_c_char(value)
        else:
            piece, i = body[i], i + 1
        if piece == "\0":
            if cut:
                break
            piece = "_"
        out.append(piece)
    return "".join(out)


def ansi_c_strings(text: str, cut: bool = True, start: int = 0) -> str:
    """Every $'...' from position `start` on replaced with what bash puts in the word (escapes decoded; with `cut`,
    nothing from a NUL on: su$'\\0 x'do runs sudo), and $"..." read as "..."; a $' with no closing quote leaves the
    rest as written. Every $' is read as one, wherever it stands (Freefall's reading without bash's quoting: it can
    only add denials); the text before `start` is kept as written."""
    out: list[str] = [text[:start]]
    i, n = start, len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if ch == "$" and i + 1 < n else ""
        if nxt == '"':
            i += 1
            continue
        if nxt != "'":
            out.append(ch)
            i += 1
            continue
        j = i + 2
        while j < n and text[j] != "'":
            j += 2 if text[j] == "\\" else 1
        if j >= n:
            out.append(text[i:])
            break
        out.append(_ansi_c_body(text[i + 2:j], cut))
        i = j + 1
    return "".join(out)


_ANSI_C_V1 = re.compile(r"\$'((?:[\w./-]|\\x[0-9a-fA-F]{1,2}+|\\[0-7]{1,3}+)*+)'")
_ANSI_C_V1_ESCAPE = re.compile(r"\\x([0-9a-fA-F]{1,2})|\\([0-7]{1,3})")


def _ansi_c_strings_v1(text: str) -> str:
    """Freefall's first reading of $'...' (hex and octal escapes in a body of word characters, cut at a NUL)."""
    def char(m: re.Match) -> str:
        ch = chr(int(m.group(1), 16) if m.group(1) else int(m.group(2), 8))
        return ch if ch == "\0" or _ANSI_C_KEEP.fullmatch(ch) else "_"
    return _ANSI_C_V1.sub(lambda m: _ANSI_C_V1_ESCAPE.sub(char, m.group(1)).split("\0", 1)[0], text)


def _invisible_gone(text: str) -> str:
    """Format characters (zero-width spaces, a soft hyphen, bidi marks) taken out: Scout's own reading."""
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


MAX_ESCAPE_STRINGS = 32         # $'...' strings in one text that the deny check reads one by one (more: denied)
_DOLLAR_QUOTE = re.compile(r"\$'")


def escape_strings(text: str) -> int:
    """How many $' a text holds."""
    return len(_DOLLAR_QUOTE.findall(text))


def deny_readings(text: str) -> list[str]:
    """The ways the shell may read `text`, for the deny check only: ${IFS} as a space, a backslash before a line
    break joined (with a space, and the shell's way, with nothing), every $'...' decoded (with and without the
    NUL cut, and Freefall's first reading), quotes in or around a bare word dropped (ba''sh, 'sh', b"a"sh), a
    backslash before a letter, digit, - . or / dropped (s\\udo, rm \\-rf), and (Scout) invisible format characters
    dropped. Each reading can only add a denial.

    Bash does not decode a $' inside "..." or '...' (but does again inside a $(...) there), so a decoy such as
    `echo "$'"` must not hide the string after it: besides reading every $' as one, the check reads the text once
    from each $' on (Scout's stand-in for Freefall's reading that follows bash's quoting, `_bash_reading`). A text
    with more than MAX_ESCAPE_STRINGS of them is refused as a whole (`shell_danger`)."""
    out: list[str] = []
    bases = [text]
    joined = _CONTINUATION.sub("", re.sub(r"\\\r\n", "", text))
    if joined != text:
        bases.append(joined)
    for base in bases:
        base = _CONTINUATION.sub(" ", _IFS.sub(" ", base))
        for variant in (base, _invisible_gone(base)):
            starts = [0] + [m.start() for m in _DOLLAR_QUOTE.finditer(variant)][1:MAX_ESCAPE_STRINGS + 1]
            reads = [_ansi_c_strings_v1(variant)] + [ansi_c_strings(variant, cut, at) for at in starts
                                                       for cut in (True, False)]
            for r in reads:
                out.append(_BACKSLASH.sub("", _QUOTED_WORD.sub(r"\2", r)))
    return list(dict.fromkeys(out))


def normalize_for_deny(text: str) -> str:
    """Every reading of `text`, joined (READINGS_SEP), as the deny patterns read it."""
    return READINGS_SEP.join(deny_readings(text))


def shell_danger(text: str) -> ShellPattern | None:
    """The first SHELL_DANGER pattern any reading of `text` matches, or None."""
    if not text:
        return None
    if escape_strings(text) > MAX_ESCAPE_STRINGS:
        return TOO_MANY_ESCAPES
    norm = normalize_for_deny(text)
    return next((p for p, rx in _DANGER if rx.search(norm)), None)


def spells_in_escapes(text: str) -> bool:
    """A $'...' whose \\x, \\u, \\U or octal escape decodes to an ASCII letter or digit, the stuff of a command
    name ($'\\x73'udo). Escapes for quotes, punctuation, whitespace and colours do not count. Linear."""
    n = len(text)
    i = text.find("$'")
    while i >= 0:
        j = i + 2
        while j < n and text[j] != "'":
            if text[j] != "\\":
                j += 1
                continue
            if j + 1 < n and text[j + 1] in "xuU01234567":
                value, j = _ansi_c_escape(text, j)
                if isinstance(value, int) and value < 0x80 and chr(value).isalnum():
                    return True
            else:
                j += 2
        i = text.find("$'", max(j - 1, i + 2))
    return False


# ================================================================================================= risky targets
# A target whose own name is one of these asks, in the task's approval mode (Freefall's "floor": send, submit,
# delete, pay, credentials, sign in …). One tuple per language, regular expressions matched as whole words
# (case-insensitive) on the name as written and normalised (`approvals.normalise`: accents folded); languages whose
# words are not split by spaces are plain substrings (`RISKY_PLAIN`). Another wording or language is one line.
RISKY_WORDS: dict[str, tuple[str, ...]] = {
    "en": (r"send(?:s|ing)?", r"sent", r"submit(?:s|ting)?", r"submissions?", r"repl(?:y|ies|ying)",
           r"forward(?:s|ing)?", r"publish(?:es|ing)?", r"post(?:s|ing)?", r"tweet(?:s|ing)?",
           r"delet(?:e|es|ing|ions?)", r"remov(?:e|es|ing|al)", r"eras(?:e|es|ing|ure)", r"trash(?:es|ing)?",
           r"empty(?:ing)?\s+(?:the\s+)?trash", r"permanently", r"uninstall(?:s|ing)?", r"format", r"rm\s+-rf",
           r"drop\s+table", r"buy(?:s|ing)?", r"purchas(?:e|es|ing)", r"pay(?:s|ing)?", r"payments?", r"checkout",
           r"plac(?:e|es|ing)\s+(?:an?\s+|the\s+|your\s+)?orders?", r"order\s+now", r"transfer(?:s|ring)?",
           r"wires?", r"passwords?", r"passcodes?", r"passphrases?", r"credentials?", r"(?:api|secret|private)\s+keys?",
           r"unsubscrib(?:e|es|ing)", r"sign(?:s|ed|ing)?", r"log(?:s|ging)?[\s-]*in", r"logins?",
           r"resend(?:s|ing)?",
           r"cancel(?:s|ing|ling)?\s+(?:my\s+|the\s+|your\s+)?(?:subscriptions?|membership|plan|account|order)"),
    "es": (r"envía", r"enviar", r"envia", r"manda", r"mandar", r"borra", r"borrar", r"elimina", r"eliminar",
           r"compra", r"comprar", r"paga", r"pagar", r"publica", r"publicar", r"transfiere", r"transferir",
           r"suprimir", r"pago", r"contraseña", r"iniciar sesión", r"darse de baja", r"darme de baja",
           r"cancelar (?:la )?suscripción", r"realizar pedido", r"firmar"),
    "fr": (r"envoie", r"envoyer", r"supprime", r"supprimer", r"efface", r"effacer", r"achète", r"acheter", r"paie",
           r"paye", r"payer", r"publie", r"publier", r"transfère", r"transférer", r"virement", r"soumettre",
           r"retirer", r"paiement", r"mot de passe", r"se connecter", r"connexion", r"se désabonner",
           r"désabonner", r"commander", r"valider la commande", r"signer"),
    "de": (r"sende", r"senden", r"schick", r"schicke", r"schicken", r"lösche", r"löschen", r"kaufe", r"kaufen",
           r"bezahle", r"bezahlen", r"zahle", r"zahlen", r"veröffentliche", r"veröffentlichen", r"überweise",
           r"überweisen", r"absenden", r"abschicken", r"einreichen", r"entfernen", r"zahlung", r"passwort",
           r"kennwort", r"anmelden", r"einloggen", r"abbestellen", r"bestellen", r"zahlungspflichtig bestellen",
           r"unterschreiben", r"signieren"),
    "pt": (r"envie", r"apague", r"apagar", r"exclua", r"excluir", r"compre", r"pague", r"publique", r"transfira",
           r"senha", r"pagamento", r"finalizar compra", r"cancelar inscrição", r"remover", r"assinar"),
    "it": (r"invia", r"inviare", r"elimina", r"cancella", r"acquista", r"paga", r"pubblica", r"accedi", r"firma"),
    "el": (r"αποστολ\w*", r"στειλ\w*", r"διαγραφ\w*", r"πληρωμ\w*", r"αγορα\w*", r"συνδεσ\w*", r"υπογραφ\w*"),
    "ru": (r"отправь", r"отправить", r"удали", r"удалить", r"купи", r"купить", r"оплати", r"оплатить",
           r"опубликуй", r"опубликовать", r"переведи", r"перевести", r"отправка", r"удаление", r"стереть",
           r"оплата", r"пароль", r"войти", r"вход", r"отписаться", r"заказать", r"оформить заказ"),
}
RISKY_PLAIN: tuple[str, ...] = (
    "أرسل", "ارسل", "احذف", "امسح", "اشتر", "ادفع", "انشر", "حذف", "إرسال", "ارسال", "دفع", "شراء", "كلمة المرور",
    "تسجيل الدخول",                                                                                  # ar
    "भेज", "हटा", "मिटा", "डिलीट", "खरीद", "भुगतान", "सबमिट", "पासवर्ड",                                   # hi
    "发送", "發送", "删除", "刪除", "购买", "購買", "支付", "付款", "提交", "密码", "密碼", "登录", "登錄",          # zh
    "送信", "削除", "購入", "支払", "投稿", "パスワード", "ログイン",                                          # ja
    "보내기", "전송", "삭제", "구매", "결제", "제출", "비밀번호", "로그인",                                    # ko
)
_RISKY = re.compile(r"(?<!\w)(?:" + "|".join(w for ws in RISKY_WORDS.values() for w in ws) + r")(?!\w)", re.I)


def risky_name(name: str) -> bool:
    """Whether an element's own name says send, delete, pay, credentials, sign … (RISKY_WORDS, RISKY_PLAIN)."""
    text = str(name or "")
    if not text.strip():
        return False
    return bool(_RISKY.search(text) or _RISKY.search(approvals.normalise(text))
                or any(w in text for w in RISKY_PLAIN))


# ============================================================================================= shortcuts (combos)
@dataclass(frozen=True)
class Combo:
    keys: frozenset[str]           # platform-neutral key names (scout/computer/keys.py)
    what: str                      # "deletes", "quits or closes", "sends"
    platforms: tuple[str, ...]     # where the shortcut means that (names in keys.PLATFORMS)


def _combo(what: str, platforms: tuple[str, ...], *keys: str) -> Combo:
    return Combo(frozenset(keys), what, platforms)


_MAC, _LINUX, _ALL = ("macos",), ("linux",), ("linux", "macos")
# Shortcuts that delete files, quit an app or close a window or tab, or send (Freefall's CONFIRM, CLOSE and SEND
# combos; Linux has macOS's delete and close shortcuts and Freefall's Windows/Linux list besides: ctrl is Control,
# alt is Alt, cmd is Super). A combo applies when
# all its keys are down together (held by earlier lines, or pressed). A new shortcut is one line.
COMBOS: tuple[Combo, ...] = (
    _combo("deletes", _ALL, "cmd", "backspace"),
    _combo("deletes", _ALL, "cmd", "shift", "backspace"),
    _combo("deletes", _ALL, "cmd", "alt", "backspace"),
    _combo("deletes", _LINUX, "shift", "delete"),
    _combo("quits or closes", _ALL, "cmd", "q"),
    _combo("quits or closes", _ALL, "cmd", "w"),
    _combo("quits or closes", _LINUX, "alt", "f4"),
    _combo("quits or closes", _LINUX, "ctrl", "f4"),
    _combo("quits or closes", _LINUX, "ctrl", "w"),
    _combo("quits or closes", _LINUX, "ctrl", "q"),
    _combo("sends", _MAC, "cmd", "enter"),
    _combo("sends", _MAC, "cmd", "shift", "d"),
    _combo("sends", _LINUX, "ctrl", "enter"),
    _combo("sends", _LINUX, "alt", "s"),
)
RETURN_CHORDS = (frozenset({"ctrl", "m"}), frozenset({"ctrl", "j"}))    # a terminal reads them as Return
CHORD_MODIFIERS = frozenset({"ctrl", "alt", "cmd"})                    # under one, a typed character is a chord
LEAVE_KEYS = frozenset({"tab", "escape"})          # keys that only leave a field (allowed in a password field)
NAVIGATION_KEYS = frozenset({"tab", "escape", "up", "down", "left", "right", "home", "end", "pageup", "pagedown"})


def combo_for(keys: Iterable[str], platform: str) -> Combo | None:
    """The first COMBOS entry for `platform` whose keys are all in `keys`."""
    down = frozenset(keys)
    return next((k for k in COMBOS if platform in k.platforms and k.keys <= down), None)


def typed_key(ch: str) -> str:
    """The key a typed character goes down as, for a chord under held keys."""
    if ch == "\n":
        return "enter"
    return {" ": "space", "\t": "tab"}.get(ch, ch.lower())


# ===================================================================================================== elements
# What an element's role (as a backend reports it: AT-SPI on Linux, AX on macOS, the names Freefall's clients use)
# says about it, after lower case and `_`/`-` read as spaces. A role not listed is "unknown": focused, it fails
# closed. Another role is one line.
LINE, MULTILINE, SEARCH, TERMINAL, PASSWORD, CONTROL, CHECK, CONTAINER = (
    "line", "multiline", "search", "terminal", "password", "control", "check", "container")
TEXT_KINDS = frozenset({LINE, MULTILINE, SEARCH, TERMINAL, PASSWORD})
ROLE_KINDS: dict[str, str] = {
    # single-line text inputs: Return submits the form they are in
    "entry": LINE, "text field": LINE, "textfield": LINE, "axtextfield": LINE, "field": LINE, "edit": LINE,
    "spin button": LINE, "spinbutton": LINE, "combo box": LINE, "combobox": LINE, "axcombobox": LINE,
    # search fields: Return only searches
    "search field": SEARCH, "searchfield": SEARCH, "axsearchfield": SEARCH, "search box": SEARCH,
    "searchbox": SEARCH, "search entry": SEARCH,
    # multi-line text (a message box, a document, an editor): Return may send
    "text": MULTILINE, "text area": MULTILINE, "textarea": MULTILINE, "axtextarea": MULTILINE,
    "document": MULTILINE, "document text": MULTILINE, "paragraph": MULTILINE, "editbar": MULTILINE,
    "text box": MULTILINE, "textbox": MULTILINE, "editable text": MULTILINE,
    # terminals: Return runs the line
    "terminal": TERMINAL, "console": TERMINAL,
    # password fields (whatever the backend's flag says)
    "password text": PASSWORD, "passwordtext": PASSWORD, "axsecuretextfield": PASSWORD, "password": PASSWORD,
    "secure text field": PASSWORD,
    # things a press acts on
    "push button": CONTROL, "button": CONTROL, "axbutton": CONTROL, "toggle button": CONTROL, "link": CONTROL,
    "axlink": CONTROL, "menu item": CONTROL, "axmenuitem": CONTROL, "page tab": CONTROL, "tab": CONTROL,
    "list item": CONTROL, "table cell": CONTROL, "tree item": CONTROL, "icon": CONTROL, "image": CONTROL,
    "menu": CONTROL, "slider": CONTROL, "split button": CONTROL, "push button menu": CONTROL,
    # fields a press only ticks or picks
    "check box": CHECK, "checkbox": CHECK, "axcheckbox": CHECK, "radio button": CHECK, "radiobutton": CHECK,
    "axradiobutton": CHECK, "check menu item": CHECK, "radio menu item": CHECK, "switch": CHECK,
    # whole windows and pages: no element of their own has focus
    "frame": CONTAINER, "window": CONTAINER, "document web": CONTAINER, "document frame": CONTAINER,
    "application": CONTAINER, "panel": CONTAINER, "filler": CONTAINER, "desktop frame": CONTAINER,
}
# Browser address bars, by their exact accessible name (never a word in a label: "Email address" is a form field).
ADDRESS_BAR_NAMES = frozenset({"address and search bar", "search or enter address", "search or enter web address"})


def role_kind(el: Element | None) -> str:
    """What the element is for the gate: one of ROLE_KINDS' values, or "unknown"."""
    if el is None:
        return "unknown"
    if el.password:
        return PASSWORD
    role = re.sub(r"[_-]+", " ", str(el.role or "")).strip().lower()
    kind = ROLE_KINDS.get(role, "unknown")
    if kind == LINE and str(el.name or "").strip().lower() in ADDRESS_BAR_NAMES:
        return SEARCH
    return kind


def names_of(el: Element | None) -> list[str]:
    return [el.name.strip()] if el is not None and str(el.name or "").strip() else []


def says_password(el: Element | None) -> bool:
    """A password field by the backend's flag, its role, or its own name (a field named Password or PIN)."""
    return el is not None and (role_kind(el) == PASSWORD or any(PASSWORD_WORDS.search(n) for n in names_of(el)))


def says_captcha(el: Element | None) -> bool:
    return el is not None and any(CAPTCHA_WORDS.search(n) for n in names_of(el))


def describe(el: Element | None) -> str:
    if el is None:
        return "nothing"
    name = c.quote(el.name[:80]) if el.name else "(no name)"
    return f"{el.role or 'element'} {name}"


class _Unknown:
    """The target cannot be known (no element table, or no mapping for a point)."""

    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN: Any = _Unknown()


# ==================================================================================================== situation
@dataclass(frozen=True)
class Situation:
    """What the gate judges a turn against: the element table read for this frame (None: it could not be read),
    the frame's mapping (screenshot pixels ↔ screen), the frame's facts and the platform."""
    elements: tuple[Element, ...] | None
    mapping: ev.Mapping | None = None
    platform: str = "linux"                 # a name in keys.PLATFORMS: which shortcuts mean what
    app: str | None = None                  # the app or window in front, for the summary
    url: str | None = None                  # the page's address when the frame shows one (S4's domain limit)
    captcha: bool = False                   # the vision role (or the backend) reported a CAPTCHA on screen
    page: dict | None = None                # page facts when known (S4 `page_kinds`: controls, frames)

    def __post_init__(self) -> None:
        if self.elements is not None:
            object.__setattr__(self, "elements", tuple(self.elements))
        if self.platform not in keytable.PLATFORMS:
            raise ValueError(f"unknown platform {self.platform!r}; the gate knows {', '.join(keytable.PLATFORMS)}")

    @property
    def readable(self) -> bool:
        return self.elements is not None

    def by_id(self, element_id: int) -> Element | None:
        return next((e for e in self.elements or () if e.id == element_id), None)

    def focused(self) -> Element | Any:
        """The focused element; UNKNOWN when the table could not be read or nothing in it has focus."""
        if self.elements is None:
            return UNKNOWN
        return next((e for e in self.elements if e.focused), UNKNOWN)

    def at_pixel(self, px: float, py: float) -> Element | None:
        """The smallest element whose rectangle holds the screenshot pixel; None when none does."""
        hits = [e for e in self.elements or () if len(e.rect) == 4 and e.rect[2] > 0 and e.rect[3] > 0
                and e.rect[0] <= px < e.rect[0] + e.rect[2] and e.rect[1] <= py < e.rect[1] + e.rect[3]]
        return min(hits, key=lambda e: e.rect[2] * e.rect[3]) if hits else None

    def at(self, point: c.Point) -> Element | None | Any:
        """The element at a command's point: UNKNOWN without a table or a mapping, or for a point off the frame."""
        if self.elements is None or self.mapping is None:
            return UNKNOWN
        try:
            return self.at_pixel(*self.mapping.shot_pixels(point))
        except ev.PlanError:
            return UNKNOWN

    def at_screen(self, pos: tuple[float, float] | None) -> Element | None | Any:
        """The element at an event position (the pointer); UNKNOWN when it is not known or not on the frame."""
        if pos is None or self.elements is None or self.mapping is None:
            return UNKNOWN
        shot = self.mapping.to_shot(*pos)
        return UNKNOWN if shot is None else self.at_pixel(*shot)

    def page_facts(self) -> tuple[bool | None, bool | None]:
        """(payment page, identity page) by S4's `page_kinds`: the frame's page facts when known, and the element
        table's text inputs and fields as controls (their own names, never a value)."""
        pay, ident = page_kinds(self.page) if self.page is not None else (None, None)
        if self.elements is not None:
            controls = [{"autocomplete": "", "type": "", "names": names_of(e)} for e in self.elements
                        if role_kind(e) in TEXT_KINDS | {CHECK} or e.password]
            tp, ti = page_kinds({"controls": controls, "frames": []})
            pay, ident = bool(pay or tp), bool(ident or ti)
        return pay, ident


# =================================================================================================== one line
@dataclass
class TypedLine:
    """The text typed since the last Return (Freefall's typed line), and whether it outgrew TYPED_LINE_CAP."""
    text: str = ""
    overflow: bool = False


@dataclass
class Line:
    """One command as a rule sees it: the command, the situation, and the state before it."""
    cmd: c.Command
    situation: Situation
    keys: frozenset[str]                    # keys held by earlier lines of the turn
    buttons: frozenset[str]                 # mouse buttons held by earlier lines
    pointer: tuple[float, float] | None     # where the pointer is (event coordinates), if known
    typed: TypedLine
    focus: Any = None                       # what has focus after earlier lines (None: as the frame says)

    # -- what the line is
    @property
    def text(self) -> str | None:
        """Typed text (type, type #N), else None."""
        return getattr(self.cmd, "typed", None) if isinstance(self.cmd, (c.Type, c.ElementType)) else None

    @property
    def chords(self) -> bool:
        """Typed characters go down as chords: a ctrl, alt or cmd is held."""
        return bool(self.keys & CHORD_MODIFIERS)

    def down(self) -> frozenset[str]:
        """The keys a press or a key hold puts down, with the keys already held."""
        if isinstance(self.cmd, c.Press):
            return frozenset(self.cmd.keys) | self.keys
        if isinstance(self.cmd, c.Hold):
            return frozenset({self.cmd.key}) | self.keys
        return frozenset()

    def pressed_keys(self) -> frozenset[str]:
        """The non-modifier keys this line presses (a press, a key hold), without the held ones."""
        if isinstance(self.cmd, c.Press):
            return frozenset(k for k in self.cmd.keys if not keytable.lookup(k).modifier)
        if isinstance(self.cmd, c.Hold) and not keytable.lookup(self.cmd.key).modifier:
            return frozenset({self.cmd.key})
        return frozenset()

    def typed_keys(self) -> list[frozenset[str]]:
        """Under a held chord modifier, the chord each typed character makes."""
        if self.text is None or not self.chords:
            return []
        return [self.keys | {typed_key(ch)} for ch in self.text]

    def enters_line(self) -> bool:
        """Return goes down: Enter pressed or held, a typed line break, or ctrl+m / ctrl+j (also as a typed m or j
        under a held ctrl)."""
        if self.text is not None:
            if "ctrl" in self.keys:
                return any(typed_key(ch) in ("m", "j", "enter") for ch in self.text)
            return "\n" in self.text
        if isinstance(self.cmd, c.Press):
            pressed = frozenset(self.cmd.keys)
        elif isinstance(self.cmd, c.Hold):
            pressed = frozenset({self.cmd.key})
        else:
            return False
        if "enter" in pressed:
            return True
        down = pressed | (self.keys & {"ctrl"})
        return any(ch <= down for ch in RETURN_CHORDS)

    def presses_focus(self) -> bool:
        """Enter or Space reaches whatever has focus: pressed or held, or typed as a space or a line break (not
        under a chord: then the characters are shortcuts)."""
        if self.text is not None:
            return not self.chords and (" " in self.text or "\n" in self.text)
        return bool(self.pressed_keys() & {"enter", "space"})

    def tab_then_press(self) -> bool:
        """Typed text that leaves the field (a Tab) and then presses whatever took focus (a space, a line break)."""
        t = self.text or ""
        i = t.find("\t")
        return i >= 0 and (" " in t[i:] or "\n" in t[i:])

    # -- what it lands on
    def pointer_after(self) -> tuple[float, float] | None:
        """Where the pointer is after this line (event coordinates), if known."""
        m = self.situation.mapping
        at = {c.Move: "at", c.Click: "at", c.Double: "at", c.Scroll: "at", c.Drag: "end"}.get(type(self.cmd))
        if at is None:
            return self.pointer
        if m is None:
            return None
        try:
            return m.point(getattr(self.cmd, at))
        except ev.PlanError:
            return None

    def presses(self) -> list[Element | None | Any]:
        """The elements a button press of this line lands on (a click, a double, both ends of a drag, a button hold
        or release at the pointer, `press #N`); [] when it presses no button."""
        s, cmd = self.situation, self.cmd
        if isinstance(cmd, (c.Click, c.Double)):
            return [s.at(cmd.at)]
        if isinstance(cmd, c.Drag):
            return [s.at(cmd.start), s.at(cmd.end)]
        if isinstance(cmd, c.HoldMouse):
            return [s.at_screen(self.pointer)]
        if isinstance(cmd, c.ReleaseMouse) and cmd.button in self.buttons:
            return [s.at_screen(self.pointer)]
        if isinstance(cmd, c.Release) and cmd.key == "all" and self.buttons:
            return [s.at_screen(self.pointer)]
        if isinstance(cmd, c.ElementPress):
            return [self.element()]
        return []

    def element(self) -> Element | None:
        """An element command's element: the table entry the model saw, or this table's by id."""
        el = getattr(self.cmd, "element", None)
        if isinstance(el, Element):
            return el
        return self.situation.by_id(getattr(self.cmd, "element_id", -1))

    def elements_of(self) -> list[Element]:
        """An element command's element as the model saw it and as the table has it now (both are checked)."""
        out = []
        for el in (getattr(self.cmd, "element", None), self.situation.by_id(getattr(self.cmd, "element_id", -1))):
            if isinstance(el, Element) and el not in out:
                out.append(el)
        return out

    def keyboard_target(self) -> Element | None | Any:
        """What keys and typing reach: `type #N`'s element, else the focused element (UNKNOWN when not known)."""
        if isinstance(self.cmd, c.ElementType):
            return self.element()
        if isinstance(self.cmd, (c.Type, c.Press, c.Hold)):
            return self.situation.focused() if self.focus is None else self.focus
        return None

    def focus_after(self) -> Any:
        """What has focus after this line, as far as the gate can tell (None: as the frame says). A click on a text
        field focuses it; `focus #N` and `type #N` focus their element; anything else that may move focus (a click
        elsewhere, `press #N`, a drag, Tab, Enter, an open, a typed Tab or line break) leaves it unknown."""
        cmd = self.cmd
        if isinstance(cmd, (c.ElementFocus, c.ElementType)):
            el = self.element()
            if isinstance(cmd, c.ElementType) and ("\t" in cmd.typed or "\n" in cmd.typed):
                return UNKNOWN
            return el if el is not None else UNKNOWN
        if isinstance(cmd, (c.Click, c.Double)):
            hit = self.situation.at(cmd.at)
            return hit if isinstance(hit, Element) and role_kind(hit) in TEXT_KINDS else UNKNOWN
        if isinstance(cmd, (c.ElementPress, c.Drag, c.HoldMouse, c.ReleaseMouse, c.Open)):
            return UNKNOWN
        if isinstance(cmd, c.Release) and cmd.key == "all" and self.buttons:
            return UNKNOWN
        if isinstance(cmd, c.Type) and ("\t" in cmd.typed or "\n" in cmd.typed):
            return UNKNOWN
        if isinstance(cmd, (c.Press, c.Hold)) and self.pressed_keys():
            shortcut = any(keytable.lookup(k).modifier for k in self.down())
            if shortcut or self.pressed_keys() & {"tab", "enter", "escape"}:
                return UNKNOWN          # a shortcut, Tab, Enter or Escape may move focus or open something
        return self.focus

    def focus_press(self) -> Element | None | Any:
        """The focused element that Enter or Space presses, when this line presses one; None otherwise."""
        if not self.presses_focus():
            return None
        target = self.keyboard_target()
        if target is UNKNOWN or target is None:
            return target
        return target if role_kind(target) in (CONTROL, CHECK) else None

    def pressed_targets(self) -> list[Element | None | Any]:
        """Every element this line presses: button presses, and a focused control Enter or Space presses."""
        out = self.presses()
        focus = self.focus_press()
        if focus is not None:
            out.append(focus)
        return out

    def known(self, targets: Iterable[Any]) -> list[Element]:
        return [t for t in targets if isinstance(t, Element)]

    # -- for S4
    def passive(self) -> bool:
        """A pure field interaction: typing one plain line into a known text field (no chord, no Tab before a press),
        a key that is not Enter or Space in one, or a click on a text field (it only focuses it)."""
        target = self.keyboard_target()
        if self.text is not None:
            return (isinstance(target, Element) and role_kind(target) in TEXT_KINDS and not self.chords
                    and "\n" not in self.text and not self.tab_then_press())
        if isinstance(self.cmd, (c.Press, c.Hold)):
            return (isinstance(target, Element) and role_kind(target) in TEXT_KINDS
                    and not self.pressed_keys() & {"enter", "space"} and not self.chords)
        if isinstance(self.cmd, (c.Click, c.ElementPress)):
            hit = self.presses()
            return bool(hit) and all(isinstance(t, Element) and role_kind(t) in TEXT_KINDS for t in hit)
        return False

    def targets_for_action(self) -> list[Element]:
        out = self.known(self.pressed_targets())
        target = self.keyboard_target()
        if isinstance(target, Element) and target not in out:
            out.append(target)
        return out

    def action(self) -> Action:
        """The S4 Action for this line: a summary (never typed text), the page's address, every name of what it
        lands on, and whether the frame is a payment or identity page (the element table, R0)."""
        targets = self.targets_for_action()
        on = ", ".join(describe(t) for t in targets)
        # The app or window title is not part of what S4 reads (the browser tools do not read a page's title
        # either): a window named "Payments" does not make every keystroke a payment. The record keeps it.
        summary = f"{self.cmd.shown()}" + (f" on {on}" if on else "")
        names = tuple(dict.fromkeys(n for t in targets for n in names_of(t)))
        pay, ident = self.situation.page_facts()
        action = Action(summary=summary, url=self.situation.url, names=names, page_payment=pay, page_identity=ident)
        return passive(action) if self.passive() else action

    @property
    def acting(self) -> bool:
        """It acts on the screen (pointer presses, keys, typing, element actions): what a CAPTCHA on screen stops."""
        return isinstance(self.cmd, (c.Click, c.Double, c.Drag, c.Type, c.Press, c.Hold, c.HoldMouse,
                                     c.ElementPress, c.ElementType, c.ElementFocus))


# ======================================================================================================== rules
def _r_shell(line: Line) -> str | None:
    hit = shell_danger(line.text) if line.text else None
    if hit:
        return f"dangerous shell text: {hit.reason}"
    if line.enters_line() and (line.typed.text or line.typed.overflow):
        whole = line.typed.text + (line.text or "" if not line.chords else "")
        hit = shell_danger(whole)
        if hit:
            return f"dangerous shell text: {hit.reason} (the whole typed line)"
    return None


def _r_password(line: Line) -> str | None:
    cmd = line.cmd
    if isinstance(cmd, (c.ElementType, c.ElementPress, c.ElementFocus)):
        for el in line.elements_of():
            if el.password or role_kind(el) == PASSWORD or (isinstance(cmd, c.ElementType) and says_password(el)):
                return f"{describe(el)} is a password field: only sign_in fills one, from the vault"
    if isinstance(cmd, c.Type) or (isinstance(cmd, (c.Press, c.Hold)) and line.pressed_keys() - LEAVE_KEYS):
        focus = line.keyboard_target()
        if isinstance(focus, Element) and says_password(focus):
            return f"the focused {describe(focus)} is a password field: only sign_in fills one, from the vault"
    for el in line.known(line.presses()):
        if el.password or role_kind(el) == PASSWORD:
            return f"{describe(el)} is a password field: only sign_in fills one, from the vault"
    return None


def _r_captcha(line: Line) -> str | None:
    if line.situation.captcha and line.acting:
        return "a CAPTCHA or bot check is on screen: Scout never solves one"
    targets = line.known(line.pressed_targets())
    if isinstance(line.cmd, (c.ElementType, c.ElementFocus)):
        targets += line.elements_of()
    kt = line.keyboard_target()
    if isinstance(kt, Element) and (line.text is not None or line.pressed_keys()):
        targets.append(kt)
    hit = next((t for t in targets if says_captcha(t)), None)
    if hit is not None:
        return f"{describe(hit)} is a CAPTCHA or bot check: Scout never solves one"
    return None


def _r_cookie(line: Line) -> str | None:
    around = [line.situation.app] if line.situation.app else []
    hit = next((t for t in line.known(line.pressed_targets()) if cookie_accept("", "", names_of(t), around)), None)
    if hit is not None:
        return f"{describe(hit)} accepts cookies or tracking: Scout never accepts them for the user"
    return None


def _r_payment(line: Line) -> str | None:
    if isinstance(line.cmd, (c.Press, c.Hold)) and not (line.pressed_keys() - NAVIGATION_KEYS) and not line.chords:
        return None                     # moving between fields commits nothing
    if not (line.pressed_targets() or line.text is not None or line.pressed_keys()):
        return None
    a = line.action()
    if needs_person(a):
        what = "identity" if (a.page_identity or any(approvals.identity_text(t) for t in a.texts())) else "payment"
        return f"a {what} action (the person decides, in every approval mode)"
    return None


def _r_risky(line: Line) -> str | None:
    hit = next((t for t in line.known(line.pressed_targets()) if any(risky_name(n) for n in names_of(t))), None)
    if hit is not None:
        return f"the target is {describe(hit)}"
    return None


def _r_combo(line: Line) -> str | None:
    chords = []
    down = line.down()
    if down and (isinstance(line.cmd, c.Press) or line.pressed_keys() or down - {
            k for k in down if keytable.lookup(k).modifier}):
        chords.append(down)
    chords += line.typed_keys()
    for keys in chords:
        hit = combo_for(keys, line.situation.platform)
        if hit is not None:
            return f"{hit.what}: {'+'.join(sorted(keys))}"
    return None


def _r_return(line: Line) -> str | None:
    if not line.enters_line():
        return None
    target = line.keyboard_target()
    if isinstance(target, Element) and role_kind(target) in (LINE, MULTILINE, TERMINAL):
        what = "runs the line" if role_kind(target) == TERMINAL else "may send or submit"
        return f"Return in {describe(target)} {what}"
    return None


def _r_unknown_focus(line: Line) -> str | None:
    if line.tab_then_press():
        return "the text moves focus (a Tab) and then presses whatever took it"
    if not (line.presses_focus() or line.enters_line()):
        return None
    target = line.keyboard_target()
    if target is UNKNOWN or target is None or role_kind(target) in ("unknown", CONTAINER):
        return "the focused element is unknown"
    if isinstance(line.cmd, c.ElementType) and role_kind(target) not in TEXT_KINDS:
        return f"{describe(target)} is not a text field"
    return None


def _r_unknown_target(line: Line) -> str | None:
    if any(t is UNKNOWN for t in line.presses()):
        return "the element at the point is unknown (no element table, or the point is off the frame)"
    return None


def _r_overflow(line: Line) -> str | None:
    if line.enters_line() and line.typed.overflow:
        return f"the typed line is over {TYPED_LINE_CAP} characters, too long to check"
    return None


def _r_escaped(line: Line) -> str | None:
    if line.text and spells_in_escapes(line.text):
        return "types text spelled in escape codes"
    return None


@dataclass(frozen=True)
class GateRule:
    name: str
    outcome: str                                   # DENIED or APPROVAL
    applies: Callable[[Line], str | None]          # the reason when it applies, else None
    gate: str | None = None                        # DENIED: the Q8 gate (a key of scout.hints.GATES)
    doc: str = ""


GATE_RULES: tuple[GateRule, ...] = (
    GateRule("shell-danger", DENIED, _r_shell, "shell-danger",
             "typed text that is dangerous shell text (SHELL_DANGER); at a Return, the whole typed line"),
    GateRule("password", DENIED, _r_password, "password",
             "typing into, pressing or focusing a password field, through any command"),
    GateRule("captcha", DENIED, _r_captcha, "captcha", "any action on a CAPTCHA or bot check, or on a frame showing one"),
    GateRule("cookie", DENIED, _r_cookie, "cookie", "a cookie or tracking accept"),
    GateRule("payment-identity", APPROVAL, _r_payment, doc="a payment or identity action, or anything but a pure field "
             "interaction on a payment or identity page (the person, in every mode)"),
    GateRule("risky-target", APPROVAL, _r_risky, doc="a target named send, delete, pay, credentials, sign …"),
    GateRule("key-combo", APPROVAL, _r_combo, doc="a shortcut that deletes, quits or closes, or sends (COMBOS)"),
    GateRule("return-sends", APPROVAL, _r_return, doc="Return or a typed line break in a message box, a form field, a "
             "document or a terminal"),
    GateRule("unknown-focus", APPROVAL, _r_unknown_focus, doc="Enter, Space, a typed space or line break with the "
             "focus unknown (fail closed)"),
    GateRule("unknown-target", APPROVAL, _r_unknown_target, doc="a pointer press with no element table (fail closed)"),
    GateRule("line-unchecked", APPROVAL, _r_overflow, doc="a Return after a typed line too long to check"),
    GateRule("escaped-text", APPROVAL, _r_escaped, doc="typed text that spells letters in escape codes"),
)


@dataclass(frozen=True)
class Verdict:
    """The gate's answer for one line. `action` is the S4 Action for an approval; `cls` its class
    (`approvals.classify`): payment, identity or irreversible, or for a denial or an allowed line the rule's name."""
    line: int
    shown: str                     # the command as it may be shown: typed text only by its length
    outcome: str                   # DENIED, APPROVAL or ALLOWED
    rule: str                      # the GATE_RULES entry that decided, or "allowed"
    reason: str = ""
    gate: str | None = None        # DENIED: the Q8 gate
    action: Action | None = field(default=None, compare=False)
    cls: str = ALLOWED
    app: str | None = None         # the app or window in front (Situation.app), for the record and the person

    def text(self) -> str:
        why = f": {self.reason}" if self.reason else ""
        return f"line {self.line} {self.outcome} ({self.rule}){why}"


def judge(line: Line) -> Verdict:
    """The first GATE_RULES entry that applies, else allowed."""
    cmd = line.cmd
    for rule in GATE_RULES:
        reason = rule.applies(line)
        if reason is None:
            continue
        app = line.situation.app
        if rule.outcome == DENIED:
            return Verdict(cmd.line, cmd.shown(), DENIED, rule.name, reason, rule.gate, None, rule.name, app)
        action = line.action()
        action = dataclasses.replace(action, summary=f"{action.summary} ({reason})")
        return Verdict(cmd.line, cmd.shown(), APPROVAL, rule.name, reason, None, action,
                       approvals.classify(action).name, app)
    return Verdict(cmd.line, cmd.shown(), ALLOWED, ALLOWED, app=line.situation.app)


# ==================================================================================================== the gate
@dataclass
class Ruling:
    """What became of one line: its verdict, what the approval policy decided (for an approval), and whether it
    may run."""
    verdict: Verdict
    runs: bool
    how: str = ""                  # "not needed", "auto", "human", or why it was denied
    gate: str | None = None        # the Q8 gate of a denial (the gate's own, or the approval policy's)

    def record(self) -> dict:
        """The decision as it is kept (Q8 / the task record): never typed text."""
        v = self.verdict
        return {"line": v.line, "command": v.shown, "outcome": v.outcome, "rule": v.rule, "class": v.cls,
                "reason": v.reason, "decision": "run" if self.runs else "refused", "how": self.how,
                "gate": self.gate, "app": v.app}


@dataclass
class Review:
    rulings: list[Ruling]
    runnable: list[c.Command]       # the lines that may run: those before the first one that may not

    @property
    def records(self) -> list[dict]:
        return [r.record() for r in self.rulings]


class Gate:
    """Judges every line of a turn before it runs, and keeps what lasts between lines and turns: the pointer and
    the line typed since the last Return. Keys and buttons held by a turn are its own (the executor lets go of
    everything at the end of each turn, C2)."""

    def __init__(self) -> None:
        self.typed = TypedLine()
        self.pointer: tuple[float, float] | None = None

    def review(self, commands: Sequence[c.Command], situation: Situation) -> list[Verdict]:
        """A verdict per line, as if each line before it ran; the gate's own state does not change."""
        out: list[Verdict] = []
        keys: set[str] = set()
        buttons: set[str] = set()
        pointer = self.pointer
        typed = TypedLine(self.typed.text, self.typed.overflow)
        focus = None
        for cmd in commands:
            line = Line(cmd, situation, frozenset(keys), frozenset(buttons), pointer, typed, focus)
            out.append(judge(line))
            pointer, focus = line.pointer_after(), line.focus_after()
            _hold(cmd, keys, buttons)
            typed = _track(line, typed)
        return out

    def decide(self, commands: Sequence[c.Command], situation: Situation, policy: ApprovalPolicy, *,
               ask_human: Callable[[str], bool] = lambda summary: False,
               on_denial: Callable[..., Any] | None = None) -> Review:
        """Review the turn, then ask the approval policy line by line. A denied line, or an approval the policy
        refuses, stops the turn there: that line and every later one do not run (a later line may depend on it),
        and no later line is asked about. Every denial becomes a Q8 hint through `on_denial(gate, refused, url=)`;
        the refused text is the line as shown, never typed text."""
        rulings: list[Ruling] = []
        runnable: list[c.Command] = []
        stopped = False
        for cmd, v in zip(commands, self.review(commands, situation)):
            if stopped:
                rulings.append(Ruling(v, False, "an earlier line may not run"))
                continue
            if v.outcome == ALLOWED:
                rulings.append(Ruling(v, True, "not needed"))
                runnable.append(cmd)
                continue
            if v.outcome == DENIED:
                rulings.append(Ruling(v, False, f"denied: {v.reason}", v.gate))
                _tell(on_denial, v.gate, f"{v.shown} ({v.reason})", situation.url)
                stopped = True
                continue
            d = policy.decide(v.action, ask_human=_with_app(ask_human, v.app))
            if d.approved:
                rulings.append(Ruling(dataclasses.replace(v, cls=d.cls), True, d.how))
                runnable.append(cmd)
                continue
            rulings.append(Ruling(dataclasses.replace(v, cls=d.cls), False, d.how, d.gate))
            if d.gate:
                _tell(on_denial, d.gate, f"{v.shown} ({v.reason})", situation.url)
            stopped = True
        return Review(rulings, runnable)

    def ran(self, commands: Sequence[c.Command], situation: Situation) -> None:
        """The lines that ran: the pointer and the typed line move on (held keys end with the turn)."""
        keys: set[str] = set()
        buttons: set[str] = set()
        for cmd in commands:
            line = Line(cmd, situation, frozenset(keys), frozenset(buttons), self.pointer, self.typed)
            self.pointer = line.pointer_after()
            _hold(cmd, keys, buttons)
            self.typed = _track(line, self.typed)


def _with_app(ask_human: Callable[[str], bool], app: str | None) -> Callable[[str], bool]:
    """The question the person is asked names the app or window in front (S4 never reads it)."""
    return (lambda summary: ask_human(f"{summary} in {app}")) if app else ask_human


def _tell(on_denial: Callable[..., Any] | None, gate: str | None, refused: str, url: str | None) -> None:
    if on_denial is None or not gate:
        return
    try:
        on_denial(gate, refused, url=url)
    except Exception:  # noqa: BLE001 - a hint that cannot be recorded never unblocks anything
        pass


def _hold(cmd: c.Command, keys: set[str], buttons: set[str]) -> None:
    if isinstance(cmd, c.Hold):
        keys.add(cmd.key)
    elif isinstance(cmd, c.Release):
        if cmd.key == "all":
            keys.clear()
            buttons.clear()
        else:
            keys.discard(cmd.key)
    elif isinstance(cmd, c.HoldMouse):
        buttons.add(cmd.button)
    elif isinstance(cmd, c.ReleaseMouse):
        buttons.discard(cmd.button)


def _line_after(text: str) -> str | None:
    """The text after its last line break that ends a line (a backslash before it continues the line), or None."""
    for i in range(len(text) - 1, -1, -1):
        if text[i] == "\n" and not (i > 0 and text[i - 1] == "\\"):
            return text[i + 1:]
    return None


def _track(line: Line, typed: TypedLine) -> TypedLine:
    """The typed line after `line` runs (Freefall's track_line): typing adds to it, a Return ends it (unless a
    backslash continues it), a lone Backspace drops its last character."""
    cmd = line.cmd
    if line.text is not None and not line.chords:
        text = typed.text + line.text
        overflow = typed.overflow
        rest = _line_after(text)
        if rest is not None:
            text, overflow = rest, False
    elif line.enters_line():
        if not typed.text.endswith("\\"):
            return TypedLine()
        text, overflow = typed.text + "\n", typed.overflow
    elif isinstance(cmd, c.Press) and cmd.keys == ("backspace",):
        text, overflow = typed.text[:-1], typed.overflow
    else:
        return typed
    if len(text) > TYPED_LINE_CAP:
        text, overflow = text[-TYPED_LINE_CAP:], True
    return TypedLine(text, overflow)
