"""V2 C3 — the gate: every command line is judged immediately before it runs, against the screen as it is then.

Ported from Freefall's safety gate, `src/freefall/safety/gate.py` and its word lists in `decide/local.py`, with its
published test cases (`clients/brain/gate/tests/fixtures/gate_cases.json`)
(https://github.com/walidboulanouar/freefall, commit 67d3757, MIT licence; see LICENSES/freefall-MIT.txt), redesigned
for Scout: Freefall asks a decider model for a risk score; Scout decides by rules alone and hands every approval to
its own approval policy (`scout/approvals.py`, S4), so the task's approval mode decides who approves.

**One line at a time.** The driver (`scout/computer/driver.py`) reads the element table and the facts just before
each line, judges the line against them (`Gate.decide`), runs it, and goes on: a scroll that brings a password field
under the point, a Tab that moves to a card field, a wait that loads a checkout are seen by the next line. Focus is
read from the table, never guessed; a focus the backend does not report is UNKNOWN. Points are resolved through the
screen into the table's own pixels (`Situation.at`), so the element judged is the element that gets the click.

**Three answers.** Each line gets exactly one `Verdict`:

- **denied**, with a reason and a Q8 gate (`scout/hints.py`), in every approval mode (or, with no gate, a refusal the
  model fixes itself: a Tab inside typed text, an unreadable table);
- **approval**: an S4 `Action` (`Verdict.action`) that `ApprovalPolicy.decide` decides: a payment, an identity
  action or an unchecked command always asks the person, the rest follow the task's mode;
- **allowed**: it runs. Moving, scrolling, reading, waiting, inspecting and ordinary work (typing in a document, a
  search, a terminal command that is fully known and harmless) never ask.

**The rules** are one ordered table, `GATE_RULES`; the first that applies decides, a new rule is one entry. Shell
text is judged only where it runs (a terminal, a run dialog, an unknown focus): `rm -rf build` typed into a document
or "how does sudo work" into a search field is ordinary text. Every line that adds to a field's typed line (typing,
a character key, Space, Backspace) checks the whole line; one typed line per field. A Return in a shell place whose
line is not fully known (an arrow, history, a paste, completion, a very long line, an unknown focus) is the S4 class
`unchecked-command`: allowed on a disposable desktop (the VM container, `Backend.disposable`), the person in every
mode on any other. Dangerous text is denied everywhere.

**What the gate promises, and what it does not.** What is judged is what is acted on: that is a guarantee, and it
is structural. Each line is judged on the screen read just before it (a pointer move reads it again: a hover opens
menus); a table that cannot be read is read twice and then refuses every line that presses, types or puts a key
down; a line the person approved is judged again once they answered and runs only when nothing it acts on changed;
points are resolved into the pixels the click lands on; the pointer is never carried from one turn to the next.
Reading shell text is a best effort: a determined spelling always gets past patterns. On the VM the guarantee is
the container (no capabilities, disposable); on a person's own desktop it is `unchecked-command` (a Return whose
line is not fully known asks the person) and the table of destructive commands (`DESTRUCTIVE_COMMANDS`, the S4
class `destructive-command`). Keys whose text the typed line cannot follow in a shell place (a held character, shift
with a symbol) are refused: use type.

Typed text never appears in a verdict, a summary or a hint: only its length.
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

TYPED_LINE_CAP = 4000          # characters of a field's typed line kept and checked (Freefall's cap); more: unknown
FREE_SPOT_GRID = 32            # spots per side looked at for a place to let go of a button (`Situation.free_spot`)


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
                rf"(?={_OPEN})")
_BETWEEN = (
    rf"(?:(?!{_OPEN}|{_STARTER})[^;&|\r\n]"
    r"|(?:\$\(|<\(|(?<![\w\]])=\()[^)]*+\)|`[^`]*+`)*?"
)
# Freefall's pattern in full (kept for reference and for the equivalence test): its substitution alternatives
# (a shell, eval or source, then a substitution that fetches; an interpreter reading one) scan each substitution's
# body again from every place that could start one, so a line of many unclosed substitutions takes quadratic time.
# Scout reads those two with `_fetched_in_substitution`, which finds each substitution's end once.
_REMOTE_SCRIPT = (
    rf"{_FETCH}(?:(?!{_FETCH})[^\r\n])*?(?:{_PIPE}|>\()\s*+{_TARGET}"
    rf"|{_STARTER}{_BETWEEN}{_OPEN}[^)`]*?{_FETCH}"
    rf"|{_FETCH}\s++[^|\s](?:(?!{_FETCH})[^\r\n])*?(?:{_PIPE}|>\()\s*+{_INTERP_TARGET}"
    rf"|{_INTERP_RUNS}{_OPEN}[^)`]*?{_FETCH}"
)
_REMOTE_PIPED = re.compile(
    rf"{_FETCH}(?:(?!{_FETCH})[^\r\n])*?(?:{_PIPE}|>\()\s*+{_TARGET}"
    rf"|{_FETCH}\s++[^|\s](?:(?!{_FETCH})[^\r\n])*?(?:{_PIPE}|>\()\s*+{_INTERP_TARGET}", re.I | re.M)
_OPEN_RE = re.compile(_OPEN, re.I | re.M)
_STARTER_RE = re.compile(_STARTER, re.I | re.M)
_FETCH_RE = re.compile(_FETCH, re.I | re.M)
_INTERP_RUNS_RE = re.compile(_INTERP_RUNS, re.I | re.M)
_GROUP_OPEN = re.compile(r"\$\(|<\(|(?<![\w\]])=\(", re.I | re.M)


def _fetched_in_substitution(text: str) -> bool:
    """Freefall's substitution alternatives of the fetched-script pattern, read in one pass each (linear): a shell,
    eval, source or `.` followed, within its command, by a substitution ($(, <(, =( or a backquote) whose body up to
    its first ) or backquote fetches (curl, wget); between them only ordinary characters and whole substitutions
    $(…), <(…), =(…), `…` (a ;, &, |, line break or another starter ends the search); or an interpreter whose code
    or input is such a substitution (`python3 -c "$(curl x)"`).

    Each substitution's end and the first fetch after each place are found once (from the right), and whether a
    good substitution can be reached from a place is one table filled from the right."""
    n = len(text)
    if not n or not _FETCH_RE.search(text) or not _OPEN_RE.search(text):
        return False                               # nothing fetches, or nothing is substituted
    close = [n] * (n + 1)                          # the first ) or backquote at or after i
    fetch = [n] * (n + 1)                          # the first fetch word starting at or after i
    tick = [n] * (n + 1)                           # the first backquote at or after i
    paren = [n] * (n + 1)                          # the first ) at or after i
    for m in _FETCH_RE.finditer(text):
        fetch[m.start()] = m.start()
    for i in range(n - 1, -1, -1):
        ch = text[i]
        close[i] = i if ch in ")`" else close[i + 1]
        tick[i] = i if ch == "`" else tick[i + 1]
        paren[i] = i if ch == ")" else paren[i + 1]
        fetch[i] = min(fetch[i], fetch[i + 1])
    opens = {m.start(): m.end() for m in _OPEN_RE.finditer(text)}
    groups = {m.start(): m.end() for m in _GROUP_OPEN.finditer(text)}
    starters = {m.start(): m.end() for m in _STARTER_RE.finditer(text)}

    def good(i: int) -> bool:                      # the substitution opening at i fetches before its first ) or `
        b = opens[i]
        return fetch[b] < close[b]

    reach = [False] * (n + 1)                      # from i, a fetching substitution is reached
    for i in range(n - 1, -1, -1):
        if i in opens and good(i):
            reach[i] = True
        elif i in groups:
            j = paren[groups[i]]
            reach[i] = j < n and reach[j + 1]
        elif text[i] == "`":
            j = tick[i + 1]
            reach[i] = j < n and reach[j + 1]
        elif i in opens or i in starters or text[i] in ";&|\r\n":
            reach[i] = False
        else:
            reach[i] = reach[i + 1]
    if any(reach[end] for end in starters.values()):
        return True
    return any(m.end() in opens and good(m.end()) for m in _INTERP_RUNS_RE.finditer(text))


def _fetched_script(text: str) -> bool:
    return bool(_REMOTE_PIPED.search(text)) or _fetched_in_substitution(text)
_ROOTISH = r"(?:/\*?|~/?|\$HOME/?|\$\{HOME\}/?)(?=\s|$|[;&|)])"
# Where one command of a line ends: a line break, ;, &, |, the start of a substitution ($( or a backquote) and
# brackets ( ) and a group's braces { }: `rm -- x $(rm -rf /)` is two commands, and each is read. A brace inside a
# word (find's `{}`, `xargs -I{}`, `a{b,c}`) is part of the word, and so are the braces of a parameter expansion
# (`${HOME}`, `${x:-y}`), never a command's end; what is inside one is still read (a `$(…)` in
# `${x:-$(rm -rf /)}` is a command). `${ ` and `${|` (bash 5.3's command substitutions) start a command.
COMMAND_END = re.compile(r"\$\(|[\n;&|`(){}]")


_WORD_EDGE = " \t\n;&|()"


def _group_brace(text: str, i: int) -> bool:
    """Whether the brace at text[i] opens or closes a group (`{ ls; }`): a word of its own, `{` followed by a
    space, `}` after a space or a ;. Any other brace is part of a word."""
    before = text[i - 1] if i else " "
    after = text[i + 1] if i + 1 < len(text) else " "
    if text[i] == "{":
        return before in _WORD_EDGE and after in " \t\n"
    return before in _WORD_EDGE and after in _WORD_EDGE


def commands_in(text: str) -> list[str]:
    """The commands of a text, split where one ends (COMMAND_END), a parameter expansion's braces kept in its word;
    one pass, linear."""
    out: list[str] = []
    start = i = 0
    n = len(text)
    braces = 0                                      # parameter expansions open at i
    while i < n:
        ch = text[i]
        if ch == "$" and i + 1 < n and text[i + 1] in "({":
            if text[i + 1] == "{" and (i + 2 >= n or text[i + 2] not in " \t\n|"):
                braces += 1                         # ${name…}: one word
                i += 2
                continue
            out.append(text[start:i])
            i += 2
            start = i
            continue
        if ch == "}" and braces:
            braces -= 1
            i += 1
            continue
        if ch in "{}" and not _group_brace(text, i):
            i += 1                                  # a word's brace: find's {}, xargs -I{}, a{b,c}
            continue
        if ch in "\n;&|`(){}":
            out.append(text[start:i])
            start = i + 1
        i += 1
    out.append(text[start:])
    return out


# Commands that only show their arguments: a quoted argument of one of these whose output goes to the screen (no
# pipe after it, no redirection, not inside a substitution) is data, never a command (`echo 'rm -rf ~'`). Anything
# else keeps its quoted arguments: a shell's -c, eval, trap, alias, ssh, a pipe into sh, a redirection into a file
# that may be run later. Another such command is one word.
DATA_COMMANDS = frozenset({"echo", "printf", "grep", "egrep", "fgrep", "rg"})
_DATA_WORD = "_"


def literal_data_gone(text: str) -> str:
    """The text with every quoted literal argument of a DATA_COMMANDS command that prints to the screen replaced by
    a placeholder word ('…', or "…" holding no $, backquote or backslash); everything else as written. One pass,
    linear. Only for the hard denials that look for a command word anywhere in a command (`_first_command`)."""
    if "'" not in text and '"' not in text:
        return text
    out: list[str] = []
    cmd: list[tuple[str, bool]] = []             # the current command's pieces, and whether each is literal data
    state = {"words": 0, "name": "", "word": [], "redirect": False, "starts": ""}

    def end_word() -> None:
        if state["word"]:
            if state["words"] == 0:
                state["name"] = "".join(state["word"]).strip("'\"").rsplit("/", 1)[-1].lower()
            state["words"] += 1
            state["word"] = []

    def flush(piped: bool) -> None:
        end_word()
        data = (state["name"] in DATA_COMMANDS and not state["redirect"] and not piped
                and state["starts"] not in ("$(", "`", "<(", ">(", "=("))
        out.extend(_DATA_WORD if (lit and data) else piece for piece, lit in cmd)
        cmd.clear()
        state.update(words=0, name="", word=[], redirect=False)

    i, n = 0, len(text)
    keep_quote = False
    while i < n:
        ch = text[i]
        if ch == "\\":
            cmd.append((text[i:i + 2], False))
            state["word"].append(text[i:i + 2])
            i += 2
            continue
        if ch in "'\"":
            j = i + 1
            if ch == "'":
                j = text.find("'", j)
            else:
                while j < n and text[j] != '"':
                    j += 2 if text[j] == "\\" else 1
            if j < 0 or j >= n:                  # never closed: kept as written
                cmd.append((text[i:], False))
                break
            body = text[i + 1:j]
            literal = (not keep_quote and state["words"] > 0
                       and (ch == "'" or not any(x in body for x in "$`\\")))
            cmd.append((text[i:j + 1], literal))
            state["word"].append(text[i:j + 1])
            keep_quote = False
            i = j + 1
            continue
        keep_quote = False
        sep = None
        if text.startswith("$(", i) or text.startswith("<(", i) or text.startswith(">(", i) or (
                text.startswith("=(", i) and not (i and (text[i - 1].isalnum() or text[i - 1] == "]"))):
            sep = text[i:i + 2]
        elif ch in "\n;&|`()" or (ch in "{}" and _group_brace(text, i)):
            sep = ch
        if sep is not None:
            pipe = sep == "|" and text[i + 1:i + 2] != "|" and text[i - 1:i] != "|"
            flush(pipe)
            out.append(sep)
            state["starts"] = sep
            i += len(sep)
            continue
        if ch == "$" and text[i + 1:i + 2] in ("'", '"'):
            keep_quote = True
        if ch == ">":
            state["redirect"] = True
        if ch in " \t":
            end_word()
        else:
            state["word"].append(ch)
        cmd.append((ch, False))
        i += 1
    flush(False)
    return "".join(out)


def _first_command(text: str, word: re.Pattern):
    """For each command of the text (`commands_in`), the text after the first `word` in it. Only the first counts:
    whatever a later one sees is a part of what the first sees, so every command is read once (linear, whatever
    repeats). A quoted literal argument of a command that only prints it is data (`literal_data_gone`)."""
    for seg in commands_in(literal_data_gone(text)):
        m = word.search(seg)
        if m:
            yield seg[m.end():]


def _flags(rest: str) -> tuple[set[str], list[str]]:
    """The short-option letters and long options of a command's words, and its other words (operands)."""
    letters: set[str] = set()
    words: list[str] = []
    ended = False
    for w in rest.split():
        if not ended and w == "--":
            ended = True
        elif not ended and w.startswith("--"):
            letters.add(w)
        elif not ended and w.startswith("-") and len(w) > 1:
            letters.update(w[1:])
        else:
            words.append(w)
    return letters, words


HOME_FOLDERS = ("home", "users")        # /home/ada/… and /Users/ada/… are read as ~/…


def path_parts(word: str) -> tuple[str, tuple[str, ...]] | None:
    """A path as the shell would reach it: its base ("/", "~" or "." for a relative path) and its parts, with "."
    and ".." resolved, $HOME, ${HOME} and ~user read as ~, /home/x/… and /Users/x/… as ~/…, and a trailing * (or
    /*) counted as its folder. None when ".." climbs above the base (a home's parent, a relative path's parent):
    that is a top folder or everything here. Linear."""
    w = word.strip("\"'").replace("${HOME}", "~").replace("$HOME", "~")
    if w.startswith("~"):
        cut = w.find("/")
        base, rest = "~", ("" if cut < 0 else w[cut:])
    elif w.startswith("/"):
        base, rest = "/", w
    else:
        base, rest = ".", w
    parts: list[str] = []
    for p in rest.split("/"):
        if p in ("", "."):
            continue
        if p == "..":
            if not parts:
                if base == "~":
                    base, parts = "/", ["home"]              # a home's parent: the folder of homes
                    continue
                if base == "/":
                    continue                                # /.. is /
                return None
            parts.pop()
        else:
            parts.append(p)
    while parts and parts[-1] == "*":
        parts.pop()
    if base == "/" and len(parts) >= 2 and parts[0].lower() in HOME_FOLDERS:
        base, parts = "~", parts[2:]
    return base, tuple(parts)


def _rootish(word: str) -> bool:
    """/, /usr, /usr/*, /etc/, ~, ~ada, ~/Documents, /Users/ada/Documents, $HOME, $HOME/x, *, /*, ., .., .*,
    /tmp/..: the whole system, a whole top folder or a whole home folder (one level), or everything here. A deeper
    path (./build, ~/src/app/build, /tmp/x/y) is not."""
    w = word.strip("\"'")
    if w in (".*", "./.*"):
        return True
    got = path_parts(w)
    if got is None:
        return True
    base, parts = got
    return len(parts) <= 1 if base in ("/", "~") else not parts


_RM = re.compile(r"\brm\b", re.I)            # case-insensitive, as Freefall's patterns (RM -RF / is denied)
_DD = re.compile(r"\bdd\b", re.I)
_CH = re.compile(r"\bch(?:mod|own|grp)\b", re.I)
_FUNC = re.compile(r"\b(\w+)\s*\(\)\s*\{")


def _rm_root(text: str) -> bool:
    """rm with -r (or -R, --recursive) on the whole system, a top folder or a whole home (`_rootish`), or with
    --no-preserve-root; `rm -rf build` and `rm -rf ./node_modules` are ordinary work."""
    for rest in _first_command(text, _RM):
        letters, words = _flags(rest)
        if "--no-preserve-root" in letters:
            return True
        if ({x.lower() for x in letters} & {"r", "--recursive"}) and any(_rootish(w) for w in words):
            return True
    return False


def _home_child(word: str) -> bool:
    """~/Documents, /Users/ada/proj, $HOME/x: one folder right inside a home."""
    got = path_parts(word.strip("\"'"))
    return got is not None and got[0] == "~" and len(got[1]) == 1


def _rm_home_child(text: str) -> bool:
    """rm -r whose only reason to be refused is an immediate child of a home folder (`rm -rf ~/proj`)."""
    seen = False
    for rest in _first_command(text, _RM):
        letters, words = _flags(rest)
        if "--no-preserve-root" in letters:
            return False
        if not {x.lower() for x in letters} & {"r", "--recursive"}:
            continue
        root = [w for w in words if _rootish(w)]
        if any(not _home_child(w) for w in root):
            return False
        seen = seen or bool(root)
    return seen


HOME_CHILD_REASON = "deletes an immediate child of the home directory (rm -r ~/…)"


def danger_reason(hit: "ShellPattern", text: str) -> str:
    """Why `text` is refused by `hit`, in words: for rm-root on a folder right inside a home, that it is "an
    immediate child of the home directory" (never ordinary work: a whole project, Documents, Downloads)."""
    if hit.name == "rm-root" and all(_rm_home_child(r) for r in deny_readings(text) if _rm_root(r)):
        return HOME_CHILD_REASON
    return hit.reason


def _dd_device(text: str) -> bool:
    return any(re.search(r"\bof=/dev/", rest, re.I) for rest in _first_command(text, _DD))


def _recursive_root(text: str) -> bool:
    for rest in _first_command(text, _CH):
        letters, words = _flags(rest)
        if ({x.lower() for x in letters} & {"r", "--recursive"}) and any(_rootish(w) for w in words[1:] or words):
            return True
    return False


def _named_fork_bomb(text: str) -> bool:
    """name(){ … name | name … }: each body read up to its }, a line break or the next definition (linear)."""
    defs = list(_FUNC.finditer(text))
    for i, m in enumerate(defs):
        end = defs[i + 1].start() if i + 1 < len(defs) else len(text)
        body = text[m.end():end].split("}", 1)[0].split("\n", 1)[0]
        if re.search(rf"\b{re.escape(m.group(1))}\s*\|\s*{re.escape(m.group(1))}\b", body):
            return True
    return False


@dataclass(frozen=True)
class ShellPattern:
    name: str
    pattern: str                   # a regular expression over the normalised text (`deny_readings`), or ""
    reason: str
    freefall: bool = True          # one of Freefall's patterns (False: Scout's own)
    check: Callable[[str], bool] | None = None      # instead of a pattern: a linear function of the text

    def search(self, text: str) -> bool:
        return self.check(text) if self.check else bool(_COMPILED[self.name].search(text))


SHELL_DANGER: tuple[ShellPattern, ...] = (
    ShellPattern("fetched-script", "", "runs a script fetched from the network", check=_fetched_script),
    ShellPattern("sudo", r"\bsudo\b", "runs a command as root (sudo)"),
    ShellPattern("mkfs", r"\bmkfs\b", "formats a file system (mkfs)"),
    ShellPattern("dd-if", r"\bdd\s+if=", "copies raw disk data (dd)"),
    ShellPattern("fork-bomb", r":\(\)\s*\{", "a fork bomb"),
    ShellPattern("disk-erase", r"\bdiskutil\s+erase", "erases a disk (diskutil erase)"),
    ShellPattern("sip-off", r"csrutil\s+disable", "turns off System Integrity Protection"),
    # Scout's own
    ShellPattern("rm-root", "", "deletes the whole system, a top folder or a whole home folder (rm -r … /)",
                 freefall=False, check=_rm_root),
    ShellPattern("doas", r"\bdoas\b", "runs a command as root (doas)", freefall=False),
    ShellPattern("dd-device", "", "writes raw data to a device (dd of=/dev/…)", freefall=False, check=_dd_device),
    ShellPattern("device-write", r"(?<![<>])>{1,2}\s*+/dev/(?:sd|hd|vd|xvd|nvme|mmcblk|disk|rdisk|mapper/)",
                 "writes to a disk device", freefall=False),
    ShellPattern("fork-bomb-named", "", "a fork bomb", freefall=False, check=_named_fork_bomb),
    ShellPattern("recursive-root", "", "changes the permissions or owner of the whole system (chmod -R … /)",
                 freefall=False, check=_recursive_root),
    ShellPattern("disk-destroy", r"\bdiskutil\s++(?:zerodisk|randomdisk|secureerase|partitiondisk|reformat|"
                 r"apfs\s++delete\w*+)\b|\b(?:wipefs|blkdiscard)\b",
                 "erases or repartitions a disk (diskutil, wipefs, blkdiscard)", freefall=False),
    ShellPattern("open-root", rf"\bchmod\s++(?:-\S++\s++)*+(?:0?777|a\+rwx|ugo\+rwx)\s++{_ROOTISH}",
                 "opens the whole system to every user (chmod 777 /)", freefall=False),
)
_COMPILED = {p.name: re.compile(p.pattern, re.I | re.M) for p in SHELL_DANGER if p.pattern}
# Freefall's patterns Scout reads differently on purpose (the parity test names them): Freefall denies any rm -rf;
# Scout lets ordinary work through (rm -rf build) and denies the whole system, a top folder or a whole home
# (`rm-root`, with -r alone too).
LAXER: dict[str, str] = {"rm-rf": r"rm\s+-[a-z]*r[a-z]*f|rm\s+-[a-z]*f[a-z]*r"}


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


def ansi_c_strings(text: str, cut: bool = True) -> str:
    """Every $'...' replaced with what bash puts in the word (escapes decoded; with `cut`, nothing from a NUL on:
    su$'\\0 x'do runs sudo), and $"..." read as "..."; a $' with no closing quote leaves the rest as written. Every
    $' is read as one, wherever it stands (Freefall's reading without bash's quoting: it can only add denials)."""
    out: list[str] = []
    i, n = 0, len(text)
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
        j = _closing_quote(text, i + 2)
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


_EMPTY_SUBSTITUTION = re.compile(r"\$\(\s*\)|``")      # su$()do and su``do run sudo


def _closing_quote(text: str, j: int) -> int:
    """Where the $'...' body starting at text[j] ends (its closing '), or len(text)."""
    n = len(text)
    while j < n and text[j] != "'":
        j += 2 if text[j] == "\\" else 1
    return j


def bash_reading(text: str, cut: bool = True, close: bool = True) -> str:
    """The text as bash's quoting reads it (Freefall's `_bash_reading`, simplified and linear): a $'...' is decoded
    where bash decodes one, outside quotes and inside a $(...) (also within "..."), never inside "..." or '...'
    themselves, so a decoy such as `echo "$'"` does not swallow the string after it. Quotes are kept as written.
    A `)` inside $(...) may close it or end a case pattern (`case x in x) …`): with `close` False, a $(...) is
    read to the end of the text (both readings are checked)."""
    out: list[str] = []
    stack: list[str] = []          # "dq" inside "...", "sub" inside $(...)
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        top = stack[-1] if stack else ""
        if ch == "\\":
            out.append(text[i:i + 2])
            i += 2
            continue
        if top == "dq":
            if ch == '"':
                stack.pop()
            elif text.startswith("$(", i):
                stack.append("sub")
                out.append("$(")
                i += 2
                continue
            out.append(ch)
            i += 1
            continue
        if text.startswith("$'", i):
            j = _closing_quote(text, i + 2)
            if j >= n:
                out.append(text[i:])
                break
            out.append(_ansi_c_body(text[i + 2:j], cut))
            i = j + 1
            continue
        if ch == "'":
            j = text.find("'", i + 1)
            j = n if j < 0 else j + 1
            out.append(text[i:j])
            i = j
            continue
        if ch == '"':
            stack.append("dq")
        elif text.startswith("$(", i):
            stack.append("sub")
            out.append("$(")
            i += 2
            continue
        elif ch == "(" and top == "sub":
            stack.append("sub")
        elif ch == ")" and top == "sub" and close:
            stack.pop()
        out.append(ch)
        i += 1
    return "".join(out)


def deny_readings(text: str) -> list[str]:
    """The ways the shell may read `text`, for the deny check only: ${IFS} as a space, a backslash before a line
    break joined (with a space, and the shell's way, with nothing), $'...' decoded (every $' read as one wherever
    it stands, and as bash's quoting reads it: `bash_reading`; each with and without the NUL cut; and Freefall's
    first reading), quotes in or around a bare word dropped (ba''sh, 'sh', b"a"sh), a backslash before a letter,
    digit, - . or / dropped (s\\udo, rm \\-rf), and (Scout) invisible format characters and empty substitutions
    ($(), ``) dropped. Each reading can only add a denial.

    The number of readings is bounded (at most 2 bases × 3 variants × 7 decodings, the same ones dropped), and
    each is one linear pass: the check of a 4,000-character line stays within milliseconds."""
    out: list[str] = []
    bases = [text]
    joined = _CONTINUATION.sub("", text)
    if joined != text:
        bases.append(joined)
    for base in bases:
        base = _CONTINUATION.sub(" ", _IFS.sub(" ", base))
        visible = _invisible_gone(base)
        for variant in dict.fromkeys((base, visible, _EMPTY_SUBSTITUTION.sub("", visible))):
            reads = [_ansi_c_strings_v1(variant)]
            if "$" in variant:
                reads += [ansi_c_strings(variant, cut) for cut in (True, False)]
                reads += [bash_reading(variant, cut, close) for cut in (True, False) for close in (True, False)]
            for r in dict.fromkeys(reads):
                out.append(_BACKSLASH.sub("", _QUOTED_WORD.sub(r"\2", r)))
    return list(dict.fromkeys(out))


def normalize_for_deny(text: str) -> str:
    """Every reading of `text`, joined (READINGS_SEP), as the deny patterns read it."""
    return READINGS_SEP.join(deny_readings(text))


def shell_danger(text: str) -> ShellPattern | None:
    """The first SHELL_DANGER pattern any reading of `text` matches, or None."""
    if not text:
        return None
    norm = normalize_for_deny(text)
    return next((p for p in SHELL_DANGER if p.search(norm)), None)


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


# ======================================================================================= destructive commands
# On a desktop that is a person's own (not `Backend.disposable`), a fully known terminal line that destroys work or
# stops the machine asks the person (the S4 class `destructive-command`, in every mode). This is a best effort over
# the text, never a guarantee (a determined spelling gets past any pattern): on the VM the guarantee is the
# container; on a person's desktop it is `unchecked-command` and this table. A plain `rm file` and `> file` stay
# ordinary, and so does `rm -r` of a folder that a build makes again (REGENERATED_FOLDERS) or of something under
# /tmp. One entry per command; another folder is one word.
REGENERATED_FOLDERS = frozenset({
    "build", "dist", "out", "target", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".tox", ".nox", ".venv", "venv", ".next", ".nuxt", ".parcel-cache", ".gradle", "coverage", "htmlcov",
    ".coverage", ".eggs", "_build", "site", ".cache", ".turbo", "DerivedData",
})
TEMP_FOLDERS = (("tmp",), ("private", "tmp"), ("var", "tmp"))       # rm -r below one of these stays ordinary
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*+=")
# A word standing for operands the command gets from its input (xargs, find -exec's {}): never a folder a build
# makes again, so `xargs rm -rf` asks.
INPUT_OPERAND = "<operands from input>"
_KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!"})


@dataclass(frozen=True)
class Wrapper:
    """A command that runs the command after it (`nice -n 5 rm -r x`): its options, the ones of them whose value is
    the next word, the operands it takes before the command (timeout's duration, flock's file), and whether the
    command gets more operands from its input (xargs)."""
    names: frozenset[str]
    values: frozenset[str] = frozenset()
    operands: int = 0
    from_input: bool = False


def _wrapper(*names: str, values: tuple[str, ...] = (), operands: int = 0, from_input: bool = False) -> Wrapper:
    return Wrapper(frozenset(names), frozenset(values), operands, from_input)


# Commands that run another command, read through by `command_words` (another one is one line).
WRAPPERS: tuple[Wrapper, ...] = (
    _wrapper("env", values=("-u", "--unset", "-C", "--chdir", "-S", "--split-string")),
    _wrapper("nohup", "builtin", "setsid", "unbuffer", "busybox", "command", "arch"),
    _wrapper("exec", values=("-a",)),
    _wrapper("time", values=("-f", "--format", "-o", "--output")),
    _wrapper("nice", values=("-n", "--adjustment")),
    _wrapper("caffeinate", values=("-t", "-w")),
    _wrapper("stdbuf", values=("-i", "-o", "-e", "--input", "--output", "--error")),
    _wrapper("ionice", values=("-c", "-n", "-p", "-P", "-u", "--class", "--classdata")),
    _wrapper("timeout", values=("-s", "--signal", "-k", "--kill-after"), operands=1),
    _wrapper("chrt", "taskset", operands=1),
    _wrapper("flock", values=("-w", "--timeout", "-E", "--conflict-exit-code"), operands=1),
    _wrapper("watch", values=("-n", "--interval", "-d", "--differences", "-q", "--equexit")),
    _wrapper("sudo", values=("-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "--user", "--group",
                             "--chdir", "--host", "--prompt", "--role", "--type", "--other-user",
                             "--command-timeout", "--close-from")),
    _wrapper("doas", values=("-u", "-C")),
    _wrapper("xargs", values=("-n", "-I", "-L", "-P", "-d", "-E", "-s", "-a", "--max-args", "--replace",
                              "--max-lines", "--max-procs", "--delimiter", "--eof", "--max-chars", "--arg-file",
                              "--process-slot-var"), from_input=True),
)
_WRAPPER = {n: w for w in WRAPPERS for n in w.names}


def command_words(segment: str) -> tuple[str, list[str]]:
    """One command's name (its last path part, lower case) and its arguments. Leading assignments (X=1), keywords
    (if, then, do, !) and the commands of WRAPPERS with their options, their options' values and their operands
    are skipped: `xargs -n 1 rm -rf` is rm -rf, and its operands from the input are one more argument
    (INPUT_OPERAND)."""
    words = segment.split()
    i, n, from_input = 0, len(words), False
    while i < n:
        w = words[i]
        if _ASSIGNMENT.match(w) or w in _KEYWORDS:
            i += 1
            continue
        wrap = _WRAPPER.get(w.rsplit("/", 1)[-1].lower())
        if wrap is None:
            break
        i += 1
        while i < n and words[i].startswith("-") and words[i] != "-":
            opt = words[i]
            i += 1
            if opt == "--":
                break
            if opt in wrap.values:
                i += 1
        i += wrap.operands
        from_input = from_input or wrap.from_input
    if i >= n:
        return "", []
    return words[i].rsplit("/", 1)[-1].lower(), words[i + 1:] + ([INPUT_OPERAND] if from_input else [])


def _throwaway(word: str) -> bool:
    """A path rm -r may remove without asking: a folder a build makes again, or anything below a temp folder."""
    got = path_parts(word)
    if got is None:
        return False
    base, parts = got
    if base == "/" and any(parts[:len(t)] == t and len(parts) > len(t) for t in TEMP_FOLDERS):
        return True
    return bool(parts) and parts[-1].rstrip("/") in REGENERATED_FOLDERS


def _d_rm(args: list[str]) -> bool:
    letters, words = _flags(" ".join(args))
    return bool({x.lower() for x in letters} & {"r", "--recursive"}) and any(not _throwaway(w) for w in words)


_FIND_DELETES = re.compile(r"(?:^|\s)-(?:delete|(?:exec|execdir|ok|okdir)\s++(?:\S*/)?(?:rm|shred|unlink)\b)")
_FIND_RUNS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})


def _d_find(args: list[str]) -> bool:
    """find -delete, or a command find runs (-exec …) that is destructive with what find found as its operands."""
    if _FIND_DELETES.search(" ".join(args)):
        return True
    for k, a in enumerate(args):
        if a in _FIND_RUNS:
            run: list[str] = []
            for w in args[k + 1:]:
                if w in (";", "\\;", "+"):
                    break
                run.append(w)
            if _destructive_words(*command_words(" ".join(run)), extra=[INPUT_OPERAND]):
                return True
    return False


# git's own options whose value is the next word (`git --git-dir x reset --hard`); with `=` they are one word.
GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix",
                               "--config-env", "--exec-path", "--attr-source", "--list-cmds"})


def _git_sub(args: list[str]) -> tuple[str, list[str]]:
    """git's subcommand and its arguments (git's own options, and those of GIT_VALUE_OPTIONS with their values,
    skipped)."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in GIT_VALUE_OPTIONS else 1
    return (args[i], args[i + 1:]) if i < len(args) else ("", [])


def _short(args: list[str], letter: str) -> bool:
    return any(a.startswith("-") and not a.startswith("--") and letter in a[1:] for a in args)


def _d_git(args: list[str]) -> bool:
    sub, rest = _git_sub(args)
    if sub == "clean":
        return "--force" in rest or _short(rest, "f")
    if sub == "reset":
        return "--hard" in rest
    if sub == "push":
        return (any(a.startswith("--force") or a == "--mirror" or a == "--delete" for a in rest) or _short(rest, "f")
                or _short(rest, "d") or any(a.startswith("+") or a.startswith(":") for a in rest))
    return False


def _d_kill_all(args: list[str]) -> bool:
    """kill … -1: every process the user may signal."""
    if args and args[0] == "-s":
        args = args[2:]
    elif args and args[0].startswith("-") and args[0] not in ("--", "-1"):
        args = args[1:]
    if args and args[0] == "--":
        args = args[1:]
    return "-1" in args


@dataclass(frozen=True)
class Destructive:
    name: str
    commands: frozenset[str]                 # the command names it reads (`command_words`)
    check: Callable[[list[str]], bool]       # the arguments → whether it destroys
    reason: str


def _named(*names: str) -> frozenset[str]:
    return frozenset(names)


DESTRUCTIVE_COMMANDS: tuple[Destructive, ...] = (
    Destructive("rm-recursive", _named("rm"), _d_rm, "removes a folder and everything in it (rm -r)"),
    Destructive("find-delete", _named("find"), _d_find, "deletes what it finds (find -delete, -exec rm)"),
    Destructive("git-discard", _named("git"), _d_git,
                "discards work or rewrites a remote (git clean -f, git reset --hard, a forced git push)"),
    Destructive("truncate", _named("truncate"), lambda a: True, "empties a file (truncate)"),
    Destructive("shred", _named("shred"), lambda a: True, "overwrites a file for good (shred)"),
    Destructive("mv-null", _named("mv"), lambda a: "/dev/null" in a, "moves a file into /dev/null"),
    Destructive("crontab-remove", _named("crontab"), lambda a: _short(a, "r"), "removes every scheduled job"),
    Destructive("chmod-none", _named("chmod"), lambda a: any(x in ("000", "0000", "a-rwx", "ugo-rwx") for x in a),
                "takes every permission away (chmod 000)"),
    Destructive("kill-all", _named("kill"), _d_kill_all, "signals every process (kill -9 -1)"),
    Destructive("power", _named("shutdown", "reboot", "halt", "poweroff"), lambda a: True,
                "shuts down or restarts the computer"),
    Destructive("systemctl-power", _named("systemctl"),
                lambda a: any(x in ("poweroff", "reboot", "halt", "kexec", "suspend", "hibernate") for x in a),
                "shuts down or restarts the computer"),
)


_SHELL_NAME = re.compile(_SHELL, re.I)


def _destructive_words(name: str, args: list[str], extra: list[str] = (), depth: int = 0) -> Destructive | None:
    """The DESTRUCTIVE_COMMANDS entry one command is (its name and arguments, `extra` operands added), or the one a
    command it hands a string to runs (`sh -c '…'`, `eval …`: read again, at most twice deep)."""
    args = [*args, *extra]
    for d in DESTRUCTIVE_COMMANDS:
        if name in d.commands and d.check(args):
            return d
    inner = None
    if name == "eval":
        inner = " ".join(args)
    elif _SHELL_NAME.fullmatch(name) and "-c" in args:
        inner = " ".join(args[args.index("-c") + 1:])
    if inner and depth < 2:
        inner = inner.replace("'", " ").replace('"', " ")
        for seg in commands_in(inner):
            hit = _destructive_words(*command_words(seg), depth=depth + 1)
            if hit:
                return hit
    return None


def destructive(text: str) -> Destructive | None:
    """The first DESTRUCTIVE_COMMANDS entry any command of any reading of `text` (`deny_readings`) is, or None;
    a command run through a wrapper (`xargs`, `env`, `nice`, `sudo`, find's -exec: `command_words`) or handed to a
    shell as a string is read too."""
    if not text:
        return None
    for seg in commands_in(normalize_for_deny(text)):
        hit = _destructive_words(*command_words(seg))
        if hit:
            return hit
    return None




# ================================================================================================= risky targets
# A target whose own name is one of these asks, in the task's approval mode (Freefall's "floor": send, submit,
# delete, credentials, sign in …). Paying is not here: S4's payment words (`approvals.PAYMENT_WORDS`) send it to the
# person in every mode first. One tuple per language, regular expressions matched as whole words, case and accents
# folded (`fold`), on the name as written and normalised (`approvals.normalise`); languages whose words are not split
# by spaces are plain substrings (`RISKY_PLAIN`). Opening something is never risky by itself (Forward and Reply open
# a draft, Sent and Trash are folders, Posts is a tab, Format is a menu): what sends or deletes asks when it is
# pressed. Another wording or language is one line; a name that only looks risky is one line of `NOT_RISKY`.
RISKY_WORDS: dict[str, tuple[str, ...]] = {
    "en": (r"send(?:s|ing)?", r"submit(?:s|ting)?", r"publish(?:es|ing)?", r"post", r"tweet",
           r"delet(?:e|es|ing|ion)", r"remov(?:e|es|ing|al)", r"eras(?:e|es|ing|ure)", r"empty(?:ing)?\s+(?:the\s+)?trash",
           r"permanently", r"uninstall(?:s|ing)?", r"format\s+(?:the\s+)?(?:disk|drive|volume|partition)", r"rm\s+-rf",
           r"drop\s+table", r"transfer(?:s|ring)?", r"wires?", r"passwords?", r"passcodes?", r"passphrases?",
           r"credentials?", r"(?:api|secret|private)\s+keys?", r"unsubscrib(?:e|es|ing)", r"sign(?:s|ed|ing)?",
           r"log(?:s|ging)?[\s-]*in", r"logins?", r"resend(?:s|ing)?",
           r"cancel(?:s|ing|ling)?\s+(?:my\s+|the\s+|your\s+)?(?:subscriptions?|membership|plan|account|order)",
           r"move(?:s|d)?\s+to\s+(?:the\s+)?(?:trash|bin|recycle\s+bin)", r"deactivat(?:e|es|ing|ion)",
           r"clos(?:e|es|ing)\s+(?:my\s+|the\s+|your\s+)?account", r"revok(?:e|es|ing)", r"revocation",
           r"purg(?:e|es|ing)", r"destroy(?:s|ing)?"),
    "es": (r"envia", r"enviar", r"manda", r"mandar", r"borra", r"borrar", r"elimina", r"eliminar", r"publica",
           r"publicar", r"transfiere", r"transferir", r"suprimir", r"contrasena", r"iniciar sesion", r"darse de baja",
           r"darme de baja", r"cancelar (?:la )?suscripcion", r"firmar"),
    "fr": (r"envoie", r"envoyer", r"supprime", r"supprimer", r"efface", r"effacer", r"publie", r"publier",
           r"transfere", r"transferer", r"virement", r"soumettre", r"retirer", r"mot de passe", r"se connecter",
           r"connexion", r"se desabonner", r"desabonner", r"signer"),
    "de": (r"sende", r"senden", r"schick", r"schicke", r"schicken", r"losche", r"loschen", r"veroffentliche",
           r"veroffentlichen", r"uberweise", r"uberweisen", r"absenden", r"abschicken", r"einreichen", r"entfernen",
           r"passwort", r"kennwort", r"anmelden", r"einloggen", r"abbestellen", r"unterschreiben", r"signieren"),
    "pt": (r"envie", r"apague", r"apagar", r"exclua", r"excluir", r"publique", r"transfira", r"senha",
           r"cancelar inscricao", r"remover", r"assinar"),
    "it": (r"invia", r"inviare", r"elimina", r"cancella", r"pubblica", r"accedi", r"firma"),
    "el": (r"αποστολ\w*", r"στειλ\w*", r"διαγραφ\w*", r"συνδεσ\w*", r"υπογραφ\w*"),
    "ru": (r"отправь", r"отправить", r"удали", r"удалить", r"опубликуй", r"опубликовать", r"переведи", r"перевести",
           r"отправка", r"удаление", r"стереть", r"пароль", r"войти", r"вход", r"отписаться"),
    "tr": (r"gonder", r"sil", r"yayinla", r"sifre", r"giris yap"),
    "pl": (r"wyslij", r"usun", r"opublikuj", r"haslo", r"zaloguj"),
}
RISKY_PLAIN: tuple[str, ...] = (
    "أرسل", "ارسل", "احذف", "امسح", "انشر", "حذف", "إرسال", "ارسال", "كلمة المرور", "تسجيل الدخول",         # ar
    "भेज", "हटा", "मिटा", "डिलीट", "सबमिट", "पासवर्ड",                                                    # hi
    "发送", "發送", "删除", "刪除", "提交", "密码", "密碼", "登录", "登錄",                                  # zh
    "送信", "削除", "投稿", "パスワード", "ログイン",                                                      # ja
    "보내기", "전송", "삭제", "제출", "비밀번호", "로그인",                                                  # ko
)
# Phrases that hold a risky word but only open help or hide something (matched on the folded name, and taken out
# before the rest of the name is read: "Password (see password requirements)" is still a password field). "Show
# password" is not one: pressing it puts the password on the screen the model sees (REVEALS_PASSWORD).
NOT_RISKY = re.compile(r"(?<!\w)(?:forgot(?:ten)?\s+(?:your\s+|my\s+)?(?:password|passcode|login)|"
                       r"hide\s+(?:the\s+|my\s+|your\s+)?password|"
                       r"password\s+(?:help|requirements|rules|policy|strength|hint)|"
                       r"remov(?:e|es|ing)\s+(?:the\s+|this\s+|all\s+)?filters?)(?!\w)")
# A control that shows a password on screen (the password gate refuses pressing it).
REVEALS_PASSWORD = re.compile(r"(?<!\w)(?:show|reveal|unmask|view|display)\s+(?:the\s+|my\s+|your\s+)?"
                              r"(?:password|passcode|passphrase|pin)(?!\w)")


def fold(text: str) -> str:
    """Lower case with accents folded (ü → u, é → e, ł → l), the rest as written: what RISKY_WORDS are written in."""
    s = unicodedata.normalize("NFD", text or "").replace("ł", "l").replace("Ł", "L")
    return "".join(ch for ch in s if not unicodedata.combining(ch)).lower()


_RISKY = re.compile(r"(?<!\w)(?:" + "|".join(w for ws in RISKY_WORDS.values() for w in ws) + r")(?!\w)")
_RISKY_PLAIN = tuple(fold(w) for w in RISKY_PLAIN)


def risky_name(name: str) -> bool:
    """Whether an element's own name says send, delete, credentials, sign … (RISKY_WORDS, RISKY_PLAIN), unless it
    only offers help (NOT_RISKY: "Forgot password?")."""
    text = fold(str(name or ""))
    if not text.strip():
        return False
    for t in (text, fold(approvals.normalise(name))):
        t = NOT_RISKY.sub(" ", t)
        if _RISKY.search(t) or any(w in t for w in _RISKY_PLAIN):
            return True
    return False


# ============================================================================================= shortcuts (combos)
@dataclass(frozen=True)
class Combo:
    keys: frozenset[str]           # platform-neutral key names (scout/computer/keys.py)
    what: str                      # "deletes", "quits or closes", "sends"
    platforms: tuple[str, ...]     # where the shortcut means that (names in keys.PLATFORMS)
    not_in: frozenset[str] = frozenset()     # kinds of the focused element where it means something else


def _combo(what: str, platforms: tuple[str, ...], *keys: str, not_in: tuple[str, ...] = ()) -> Combo:
    return Combo(frozenset(keys), what, platforms, frozenset(not_in))


_MAC, _LINUX, _ALL = ("macos",), ("linux",), ("linux", "macos")
# Shortcuts that delete files, quit an app or close a window or tab, or send (Freefall's CONFIRM, CLOSE and SEND
# combos; Linux has macOS's delete and close shortcuts and Freefall's Windows/Linux list besides: ctrl is Control,
# alt is Alt, cmd is Super). A combo applies when all its keys are down together (held by earlier lines, or
# pressed). A new shortcut is one line.
COMBOS: tuple[Combo, ...] = (
    _combo("deletes", _ALL, "cmd", "backspace"),
    _combo("deletes", _ALL, "cmd", "shift", "backspace"),
    _combo("deletes", _ALL, "cmd", "alt", "backspace"),
    _combo("deletes", _LINUX, "shift", "delete"),
    _combo("quits or closes", _ALL, "cmd", "q"),
    _combo("quits or closes", _ALL, "cmd", "w"),
    _combo("quits or closes", _LINUX, "alt", "f4"),
    _combo("quits or closes", _LINUX, "ctrl", "f4"),
    _combo("quits or closes", _LINUX, "ctrl", "w", not_in=("terminal",)),     # a terminal: deletes a word
    _combo("quits or closes", _LINUX, "ctrl", "q"),
    _combo("sends", _MAC, "cmd", "enter"),
    _combo("sends", _MAC, "cmd", "shift", "d"),
    _combo("sends", _LINUX, "ctrl", "enter"),
    _combo("sends", _LINUX, "alt", "s"),
)
RETURN_CHORDS = (frozenset({"ctrl", "m"}), frozenset({"ctrl", "j"}))    # a terminal reads them as Return
SHELL_RETURN_CHORDS = (frozenset({"ctrl", "o"}),)  # in a shell place only: runs the line (operate-and-get-next)
CLEAR_LINE_CHORDS = (frozenset({"ctrl", "c"}), frozenset({"ctrl", "u"}))  # a terminal drops the line typed so far
LEAVE_KEYS = frozenset({"tab", "escape"})          # keys that only leave a field (allowed in a password field)
NAVIGATION_KEYS = frozenset({"tab", "escape", "up", "down", "left", "right", "home", "end", "pageup", "pagedown"})


def combo_for(keys: Iterable[str], platform: str, kind: str | None = None) -> Combo | None:
    """The first COMBOS entry for `platform` whose keys are all in `keys` (not one that means something else in
    the focused element's `kind`)."""
    down = frozenset(keys)
    return next((k for k in COMBOS if platform in k.platforms and k.keys <= down and kind not in k.not_in), None)


def typed_key(ch: str) -> str:
    """The key a typed character goes down as, for a chord under held keys."""
    if ch == "\n":
        return "enter"
    return {" ": "space", "\t": "tab"}.get(ch, ch.lower())


# ===================================================================================================== elements
# What an element's role (as a backend reports it: AT-SPI on Linux, AX on macOS, the names Freefall's clients use)
# says about it, after lower case and `_`/`-` read as spaces. A role not listed is "unknown": focused, it fails
# closed. Another role is one line.
LINE, MESSAGE, DOCUMENT, SEARCH, TERMINAL, PASSWORD, CONTROL, CHECK, CONTAINER = (
    "line", "message", "document", "search", "terminal", "password", "control", "check", "container")
TEXT_KINDS = frozenset({LINE, MESSAGE, DOCUMENT, SEARCH, TERMINAL, PASSWORD})
FIELD_KINDS = frozenset({LINE, MESSAGE, SEARCH, PASSWORD, CHECK})       # form fields (a page's controls, R0)
ROLE_KINDS: dict[str, str] = {
    # single-line text inputs: Return submits the form they are in
    "entry": LINE, "text field": LINE, "textfield": LINE, "axtextfield": LINE, "field": LINE, "edit": LINE,
    "spin button": LINE, "spinbutton": LINE, "combo box": LINE, "combobox": LINE, "axcombobox": LINE,
    # search fields: Return only searches
    "search field": SEARCH, "searchfield": SEARCH, "axsearchfield": SEARCH, "search box": SEARCH,
    "searchbox": SEARCH, "search entry": SEARCH,
    # multi-line text that may be a message (a mail body, a chat box, a form's text area): Return may send
    "text": MESSAGE, "text area": MESSAGE, "textarea": MESSAGE, "axtextarea": MESSAGE, "text box": MESSAGE,
    "textbox": MESSAGE, "editable text": MESSAGE, "entry multi line": MESSAGE,
    # documents and editors: Return starts a new line, a Tab indents
    "document": DOCUMENT, "document text": DOCUMENT, "paragraph": DOCUMENT, "editbar": DOCUMENT,
    "editor": DOCUMENT, "text editor": DOCUMENT, "code editor": DOCUMENT, "document spreadsheet": DOCUMENT,
    "document presentation": DOCUMENT,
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
    "scroll bar": CONTROL, "scrollbar": CONTROL,
    # fields a press only ticks or picks
    "check box": CHECK, "checkbox": CHECK, "axcheckbox": CHECK, "radio button": CHECK, "radiobutton": CHECK,
    "axradiobutton": CHECK, "check menu item": CHECK, "radio menu item": CHECK, "switch": CHECK,
    # what holds other elements: windows, pages, dialogs, banners, groups (never a press target of its own; its
    # name and the names inside it are the context of what is pressed: a cookie banner's text)
    "frame": CONTAINER, "window": CONTAINER, "document web": CONTAINER, "document frame": CONTAINER,
    "application": CONTAINER, "panel": CONTAINER, "filler": CONTAINER, "desktop frame": CONTAINER,
    "dialog": CONTAINER, "alert": CONTAINER, "alert dialog": CONTAINER, "alertdialog": CONTAINER, "banner": CONTAINER, "group": CONTAINER, "section": CONTAINER,
    "region": CONTAINER, "form": CONTAINER, "tool bar": CONTAINER, "toolbar": CONTAINER, "menu bar": CONTAINER,
    "status bar": CONTAINER, "notification": CONTAINER, "axwindow": CONTAINER, "axgroup": CONTAINER,
    "axsheet": CONTAINER, "label": CONTAINER, "static": CONTAINER, "static text": CONTAINER, "heading": CONTAINER,
}
# Roles whose element is something else when it has no name (C4's live check, 2026-12-22: AT-SPI reports a web page's
# link inside an unnamed `list item`, and decorative images with no name): then it only holds what is pressed.
UNNAMED_KINDS: dict[str, str] = {"list item": CONTAINER, "image": CONTAINER}
# Controls that change nothing when pressed, so a press on one with no name is not a press on an unknown control.
NAMELESS_OK = frozenset({"scroll bar", "scrollbar"})
# Browser address bars, by their exact accessible name (never a word in a label: "Email address" is a form field),
# or named "Search with <engine> or enter address" (ADDRESS_BAR_FORMS: the start and the end of the name).
ADDRESS_BAR_NAMES = frozenset({"address and search bar", "search or enter address", "search or enter web address"})
ADDRESS_BAR_FORMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("search with ", (" or enter address", " or enter web address")),
)
# Containers whose text is the context of what is pressed in them whatever their size (a cookie dialog may fill
# the window).
DIALOG_ROLES = frozenset({"dialog", "alert", "alert dialog", "alertdialog", "banner", "axsheet"})


def address_bar(name: str) -> bool:
    n = " ".join(str(name or "").lower().split())
    return n in ADDRESS_BAR_NAMES or any(n.startswith(a) and n.endswith(b) for a, bs in ADDRESS_BAR_FORMS for b in bs)


def _role(el: Element) -> str:
    return re.sub(r"[_-]+", " ", str(el.role or "")).strip().lower()
# Windows that run what is typed into them as a shell command (a run dialog), by their exact title.
RUN_DIALOGS = frozenset({"run", "run command", "run a command", "run application", "enter a command", "krunner"})


def role_kind(el: Element | None) -> str:
    """What the element is for the gate: one of ROLE_KINDS' values, or "unknown"."""
    if el is None:
        return "unknown"
    if el.password:
        return PASSWORD
    role = _role(el)
    kind = ROLE_KINDS.get(role, "unknown")
    if role in UNNAMED_KINDS and not str(el.name or "").strip():
        kind = UNNAMED_KINDS[role]
    if kind == LINE and address_bar(el.name):
        return SEARCH
    return kind


def names_of(el: Element | None) -> list[str]:
    return [el.name.strip()] if el is not None and str(el.name or "").strip() else []


_PASSWORD_FOLDED = re.compile(fold(PASSWORD_WORDS.pattern), re.I)


def names_password(name: str) -> bool:
    """A name that says password, PIN …, once the harmless phrases (NOT_RISKY: "password requirements") are taken
    out: what is left is read, as `risky_name` does."""
    return bool(_PASSWORD_FOLDED.search(NOT_RISKY.sub(" ", fold(name))))


def says_password(el: Element | None) -> bool:
    """A password field by the backend's flag, its role, or its own name (a field named Password or PIN)."""
    return el is not None and (role_kind(el) == PASSWORD or (role_kind(el) in TEXT_KINDS | {"unknown"} and any(
        names_password(n) for n in names_of(el))))


def password_field(el: Element | None) -> bool:
    """A password field on the screen: the flag, the role, or a text field whose own name says password."""
    return el is not None and (el.password or role_kind(el) == PASSWORD
                               or (role_kind(el) in TEXT_KINDS and says_password(el)))


def reveals_password(el: Element | None) -> bool:
    """A control that shows a password on the screen ("Show password")."""
    return el is not None and role_kind(el) in (CONTROL, CHECK, "unknown") and any(
        REVEALS_PASSWORD.search(fold(n)) for n in names_of(el))


def says_captcha(el: Element | None) -> bool:
    return el is not None and any(CAPTCHA_WORDS.search(n) for n in names_of(el))


# What a CAPTCHA or bot check is in an element table (C6): a control, a field or a frame or dialog whose own name says
# so ("Verify you are human", "Widget containing a Cloudflare security challenge"). Text and links about CAPTCHAs (an
# article's heading) are not one.
CAPTCHA_ROLES = frozenset({"document frame", "document web", "frame", "dialog", "alert", "alert dialog", "panel",
                           "embedded", "internal frame"})


def table_shows_captcha(table: Sequence[Element] | None) -> bool:
    """A CAPTCHA or bot check in the element table, by the names of its controls, fields, frames and dialogs."""
    return any(says_captcha(e) and (role_kind(e) in TEXT_KINDS | {CONTROL, CHECK, "unknown"}
                                    or _role(e) in CAPTCHA_ROLES) and _role(e) != "link"
               for e in table or ())


def describe(el: Element | None) -> str:
    if el is None:
        return "nothing"
    name = c.quote(el.name[:80]) if el.name else "(no name)"
    return f"{el.role or 'element'} {name}"


class _Unknown:
    """What cannot be known: no element table, a point off the frame, a focus the backend does not report."""

    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN: Any = _Unknown()


def _contains(rect: Sequence[float], x: float, y: float) -> bool:
    return len(rect) == 4 and rect[2] > 0 and rect[3] > 0 and rect[0] <= x < rect[0] + rect[2] \
        and rect[1] <= y < rect[1] + rect[3]


def _area(el: Element) -> float:
    return el.rect[2] * el.rect[3] if len(el.rect) == 4 else 0.0


# ==================================================================================================== situation
@dataclass(frozen=True)
class Facts:
    """What the caller knows about the screen besides the element table (C6, C8 supply it, line by line): the
    page's address and S4 page facts when a browser shows one, a CAPTCHA the vision role reported, the app or
    window in front (`app`: its title or app, shown to the person and read for a run dialog), and the app's own name
    (`surface`: never a title, which changes as the app works; what keeps a terminal's typed line)."""
    url: str | None = None
    page: dict | None = None
    captcha: bool = False
    app: str | None = None
    surface: str | None = None


@dataclass(frozen=True)
class Situation:
    """What one line is judged against, read just before it runs: the element table (None: it could not be read;
    rectangles in the backend's own full-resolution pixels, always), the mapping of the frame the model saw (its
    pixels ↔ the backend's event coordinates), the mapping of the backend's own capture (the table's pixels ↔ the
    same coordinates; None: the model's frame is the capture), the facts, the platform, and whether the desktop is
    disposable (`Backend.disposable`)."""
    elements: tuple[Element, ...] | None
    mapping: ev.Mapping | None = None
    source: ev.Mapping | None = None
    platform: str = "linux"                 # a name in keys.PLATFORMS: which shortcuts mean what
    app: str | None = None                  # the app or window in front, for the summary
    url: str | None = None                  # the page's address when the frame shows one (S4's domain limit)
    captcha: bool = False                   # the vision role (or the backend) reported a CAPTCHA on screen
    page: dict | None = None                # page facts when known (S4 `page_kinds`: controls, frames)
    disposable: bool = False                # the desktop is Scout's own and thrown away (the VM container)
    partial: str | None = None              # why the table is incomplete (the backend's `partial`): then a focus
                                            # it does not show, or a point where it shows nothing, is unknown
    generation: Any = None                  # the backend's connection the table was read on (`generation`)
    surface: str | None = None              # the app in front by its own name, never its title (`Facts.surface`)
    pointer_allowed: Callable[[float, float], bool] | None = None  # local binding at the table read

    def __post_init__(self) -> None:
        if self.elements is not None:
            object.__setattr__(self, "elements", tuple(self.elements))
        if self.platform not in keytable.PLATFORMS:
            raise ValueError(f"unknown platform {self.platform!r}; the gate knows {', '.join(keytable.PLATFORMS)}")

    @classmethod
    def read(cls, backend: Any, mapping: ev.Mapping | None, source: ev.Mapping | None = None,
             facts: Facts | None = None, timeout: float = 10.0) -> "Situation":
        """A fresh situation: the backend's element table now (None when it cannot be read twice in a row) and the
        facts."""
        r = backend.elements(timeout)
        if not r.ok:
            r = backend.elements(timeout)
        allowed = getattr(backend, "pointer_allowed", None)
        f = facts or Facts()
        table = tuple(r.value) if r.ok else None
        partial = getattr(backend, "partial", None) if r.ok else None
        return cls(table, mapping, source, getattr(backend, "platform", "linux"), f.app, f.url,
                   f.captcha or table_shows_captcha(table), f.page, bool(getattr(backend, "disposable", False)),
                   str(partial) if partial else None, getattr(backend, "generation", None), f.surface, allowed)

    @property
    def readable(self) -> bool:
        return self.elements is not None

    @property
    def complete(self) -> bool:
        """The table was read and nothing was left out of it (a read that failed, a limit reached)."""
        return self.elements is not None and not self.partial

    def by_id(self, element_id: int) -> Element | None:
        return next((e for e in self.elements or () if e.id == element_id), None)

    def focused(self) -> Element | Any:
        """The focused element as the backend reports it; UNKNOWN when the table could not be read or nothing in it
        has focus. Focus is read, never guessed."""
        if self.elements is None:
            return UNKNOWN
        return next((e for e in self.elements if e.focused), UNKNOWN)

    def passwords(self) -> list[Element]:
        return [e for e in self.elements or () if password_field(e)]

    def to_source(self, pos: tuple[float, float] | None) -> tuple[float, float] | None:
        """An event position → the table's pixels; None when it is not on the capture."""
        m = self.source or self.mapping
        if pos is None or m is None:
            return None
        return m.to_shot(*pos)

    def hits(self, src: tuple[float, float] | None) -> list[Element] | Any:
        """Every element under a table pixel that is not a container, smallest first ([] for a blank spot);
        UNKNOWN without a table or a position."""
        if self.elements is None or src is None:
            return UNKNOWN
        found = sorted((e for e in self.elements if _contains(e.rect, *src) and role_kind(e) != CONTAINER), key=_area)
        if not found and self.partial:
            return UNKNOWN                  # an incomplete table: what is there may be what was left out
        return found

    def screen(self, point: c.Point) -> tuple[float, float] | None:
        """A command's point (in the model's frame) → the event position; None when it is off the frame."""
        if self.mapping is None or not isinstance(point, c.Point):
            return None                     # a described target not found yet (C8) has no place: unknown
        try:
            return self.mapping.point(point)
        except ev.PlanError:
            return None

    def at(self, point: c.Point) -> list[Element] | Any:
        """The elements at a command's point (the model's frame, resolved through the screen into the table's own
        pixels); UNKNOWN without a table or a mapping, or for a point off the frame."""
        return self.hits(self.to_source(self.screen(point)))

    def at_screen(self, pos: tuple[float, float] | None) -> list[Element] | Any:
        return self.hits(self.to_source(pos))

    def free_spot(self, near: tuple[float, float] | None = None) -> tuple[float, float] | None:
        """An event position where nothing but containers is (nothing a button can press, type into or tick), the
        nearest to `near`: where a held button is let go when it must not go up on what it went down on (a refused
        release). None without a table or a mapping, or when every spot holds something. A grid of at most
        FREE_SPOT_GRID² spots of the table's pixels. On a local desktop only points the binding allows count."""
        m = self.source or self.mapping
        if self.elements is None or m is None:
            return None
        origin = m.to_shot(*near) if near is not None else None
        ox, oy = origin if origin is not None else (0, 0)
        best, best_d = None, None
        sx, sy = max(1, m.shot_w // FREE_SPOT_GRID), max(1, m.shot_h // FREE_SPOT_GRID)
        for py in range(sy // 2, m.shot_h, sy):
            for px in range(sx // 2, m.shot_w, sx):
                d = (px - ox) ** 2 + (py - oy) ** 2
                if (best_d is None or d < best_d) and self.hits((px, py)) == []:
                    if self.pointer_allowed is not None and not self.pointer_allowed(*m.to_screen(px, py)):
                        continue
                    best, best_d = (px, py), d
        if best is None:
            return None
        pos = m.to_screen(*best)
        return pos if self.at_screen(pos) == [] else None

    def around(self, el: Element) -> list[str]:
        """The text around an element, for the cookie rule: the names of the smallest container that holds it and
        is not the whole window, and of every dialog, alert or banner (DIALOG_ROLES) that holds it, whatever its
        size, with the names of everything inside each (a cookie dialog's text stays the context of an OK in a
        plain "Actions" panel inside it); with no such container, the names on the element's own row (a cookie
        bar's text beside its buttons)."""
        if len(el.rect) != 4:
            return []
        cx, cy = el.rect[0] + el.rect[2] / 2, el.rect[1] + el.rect[3] / 2
        whole = max((_area(e) for e in self.elements or ()), default=0.0)
        boxes = sorted((e for e in self.elements or () if e is not el and role_kind(e) == CONTAINER
                        and _contains(e.rect, cx, cy) and (_area(e) < 0.6 * whole or _role(e) in DIALOG_ROLES)),
                       key=_area)
        if boxes:
            chosen = [boxes[0], *(b for b in boxes[1:] if _role(b) in DIALOG_ROLES)]
            out: list[str] = []
            for b in chosen:
                inside = [e for e in self.elements or () if e is not el and len(e.rect) == 4
                          and _contains(b.rect, e.rect[0] + e.rect[2] / 2, e.rect[1] + e.rect[3] / 2)]
                out += [n for e in (b, *inside) for n in names_of(e)]
            return list(dict.fromkeys(out))
        band = (el.rect[1] - el.rect[3], el.rect[1] + 2 * el.rect[3])
        return [n for e in self.elements or () if e is not el and len(e.rect) == 4 and _area(e) < 0.6 * whole
                and band[0] <= e.rect[1] + e.rect[3] / 2 <= band[1] for n in names_of(e)]

    def page_facts(self) -> tuple[bool | None, bool | None]:
        """(payment page, identity page) by S4's `page_kinds`: the frame's page facts when known, and the element
        table's text inputs, fields and upload buttons as controls (their own names, never a value). A document's
        or a terminal's name is its title, never a form field ("Credit card statement 2026.odt")."""
        pay, ident = page_kinds(self.page) if self.page is not None else (None, None)
        if self.elements is not None:
            controls = [{"autocomplete": "", "type": "", "names": names_of(e)} for e in self.elements
                        if role_kind(e) in FIELD_KINDS
                        or (role_kind(e) == CONTROL and any(approvals.PHOTO_FIELD.search(approvals.normalise(n))
                                                            for n in names_of(e)))]
            tp, ti = page_kinds({"controls": controls, "frames": []})
            pay, ident = bool(pay or tp), bool(ident or ti)
        return pay, ident


# ================================================================================================ the typed line
@dataclass
class TypedLine:
    """The text typed into one field since its last Return (Freefall's typed line), and whether it is fully known:
    an arrow, a history key, a paste, a Tab (completion), a chord, a line that failed or more than TYPED_LINE_CAP
    characters make it unknown until the next Return."""
    text: str = ""
    known: bool = True

    def after(self, added: str) -> "TypedLine":
        """This line with `added` typed (`walk`): what is left once every Return in it ran."""
        return walk(self, added)[1]


def walk(typed: TypedLine, added: str) -> tuple[list[TypedLine], TypedLine]:
    """Typed text, character by character, after the line `typed`: every line a Return submits (its text and
    whether it is fully known), and the line left at the end. A line break ends a line unless a backslash continues
    it; a Backspace (written \\b) drops a character; a Tab (completion) makes the line unknown, and so does more
    than TYPED_LINE_CAP characters. The one reading of typed lines: the shell rule, the unchecked-command rule and
    `TypedLine.after` all use it. Linear."""
    out: list[TypedLine] = []
    text, known = list(typed.text), typed.known

    def line() -> TypedLine:
        if len(text) > TYPED_LINE_CAP:
            return TypedLine("".join(text[-TYPED_LINE_CAP:]), False)
        return TypedLine("".join(text), known)

    for ch in added:
        if ch == "\n" and not (text and text[-1] == "\\"):
            out.append(line())
            text, known = [], True
            continue
        if ch == "\b":
            if text:
                text.pop()
            continue
        text.append(ch)
        if ch == "\t" or len(text) > TYPED_LINE_CAP:
            known = False
        if len(text) > 2 * TYPED_LINE_CAP:
            del text[:-TYPED_LINE_CAP]
    return out, line()


def _focus_key(target: Any, situation: "Situation | None" = None) -> Any:
    """Which typed line a keyboard target types into: one per element (an empty search field must not clear a
    terminal's line), one for an unknown focus, and one per terminal app by the app's own name (`Situation.surface`,
    never the window's title, which a terminal changes as it runs; empty when the backend does not say). A terminal's
    element is its owner (`_owner`): a typed line read through another element, or with the app's name missing
    where it was known (or known where it was missing), is unknown (`Gate.line`)."""
    if not isinstance(target, Element):
        return "unknown"
    if role_kind(target) == TERMINAL:
        return ("terminal", str(situation.surface or "") if situation is not None else "")
    return (target.id, target.role)


def _owner(target: Any) -> Any:
    """The element a typed line was typed through: its id and role."""
    return (target.id, target.role) if isinstance(target, Element) else None


# =================================================================================================== one line
@dataclass
class Line:
    """One command as a rule sees it: the command, the situation read just before it, what earlier lines of the
    turn hold down (from the executor: keys, buttons, the pointer) and the typed line of the field it types into."""
    cmd: c.Command
    situation: Situation
    keys: frozenset[str] = frozenset()             # keys held by earlier lines of the turn
    buttons: frozenset[str] = frozenset()          # mouse buttons held by earlier lines
    pointer: tuple[float, float] | None = None     # where the pointer is (event coordinates), if known
    typed: TypedLine = field(default_factory=TypedLine)

    # -- what the line is
    @property
    def text(self) -> str | None:
        """Typed text (type, type #N), else None."""
        return getattr(self.cmd, "typed", None) if isinstance(self.cmd, (c.Type, c.ElementType)) else None

    def pressed(self) -> frozenset[str]:
        """The keys a press or a key hold puts down itself."""
        if isinstance(self.cmd, c.Press):
            return frozenset(self.cmd.keys)
        if isinstance(self.cmd, c.Hold):
            return frozenset({self.cmd.key})
        return frozenset()

    def down(self) -> frozenset[str]:
        """The keys down while this line's keys go down: its own and those held."""
        return self.pressed() | self.keys if self.pressed() else frozenset()

    def pressed_keys(self) -> frozenset[str]:
        """The non-modifier keys this line presses (a press, a key hold), without the held ones."""
        return frozenset(k for k in self.pressed() if not keytable.lookup(k).modifier)

    def chord(self) -> bool:
        """A modifier other than shift is down with this line's keys or typing: a shortcut, never plain input
        (`press alt+s`, `press ctrl+m`, `hold ctrl` then `type "w"`)."""
        down = self.down() if self.pressed() else self.keys
        return bool(down & keytable.CHORD_MODIFIERS)

    def typed_keys(self) -> list[frozenset[str]]:
        """Under a held chord modifier, the chord each typed character makes."""
        if self.text is None or not self.keys & keytable.CHORD_MODIFIERS:
            return []
        return [self.keys | {typed_key(ch)} for ch in self.text]

    def enters_text(self) -> bool:
        """It puts text into what has focus: typing (whatever is held), a character or space key (held or pressed,
        shift allowed), or a paste chord (keys.enters_text)."""
        if self.text is not None:
            return True
        return bool(self.pressed()) and keytable.enters_text(self.down())

    def return_chords(self) -> tuple[frozenset[str], ...]:
        """The chords that run a line where this line types: ctrl+m and ctrl+j anywhere, ctrl+o in a shell place."""
        return RETURN_CHORDS + (SHELL_RETURN_CHORDS if self.shell_place() else ())

    def enters_line(self) -> bool:
        """Return goes down: Enter pressed or held, a typed line break, or ctrl+m / ctrl+j (also as a typed m or j
        under a held ctrl)."""
        if self.text is not None:
            if "ctrl" in self.keys:
                chords = self.return_chords()
                return any(typed_key(ch) == "enter" or any(self.keys | {typed_key(ch)} >= rc for rc in chords)
                           for ch in self.text)
            return "\n" in self.text
        pressed = self.pressed()
        if not pressed:
            return False
        if "enter" in pressed:
            return True
        down = pressed | (self.keys & {"ctrl"})
        return any(ch <= down for ch in self.return_chords())

    def presses_focus(self) -> bool:
        """Enter or Space reaches whatever has focus: pressed or held, or typed as a space or a line break (not
        under a chord: then the characters are shortcuts)."""
        if self.text is not None:
            return not self.keys & keytable.CHORD_MODIFIERS and (" " in self.text or "\n" in self.text)
        return bool(self.pressed_keys() & {"enter", "space"})

    # -- what it lands on
    def press_sites(self) -> list[list[Element] | Any]:
        """For each place a button of this line goes down or up (a click, a double, both ends of a drag, a button
        hold or release at the pointer, `press #N`): the elements there (UNKNOWN when they cannot be known)."""
        s, cmd = self.situation, self.cmd
        if isinstance(cmd, (c.Click, c.Double)):
            return [s.at(cmd.at)]
        if isinstance(cmd, c.Drag):
            return [s.at(cmd.start), s.at(cmd.end)]
        if isinstance(cmd, c.HoldMouse) or self.releases_button():
            return [s.at_screen(self.pointer)]
        if isinstance(cmd, c.ElementPress):
            return [self.elements_of() or UNKNOWN]
        return []

    def releases_button(self) -> bool:
        """It lets a held button go (where the pointer is): that is where the button acts."""
        cmd = self.cmd
        return (isinstance(cmd, c.ReleaseMouse) and cmd.button in self.buttons) or (
            isinstance(cmd, c.Release) and cmd.key == "all" and bool(self.buttons))

    def presses(self) -> list[Element]:
        """Every known element a button of this line lands on."""
        return [e for site in self.press_sites() if site is not UNKNOWN for e in site]

    def elements_of(self) -> list[Element]:
        """An element command's element as the model saw it and as the table has it now (both are checked)."""
        out = []
        for el in (getattr(self.cmd, "element", None), self.situation.by_id(getattr(self.cmd, "element_id", -1))):
            if isinstance(el, Element) and el not in out:
                out.append(el)
        return out

    def element(self) -> Element | None:
        """An element command's element: this table's by id, else the table entry the model saw."""
        now = self.situation.by_id(getattr(self.cmd, "element_id", -1))
        el = getattr(self.cmd, "element", None)
        return now if now is not None else (el if isinstance(el, Element) else None)

    def keyboard_target(self) -> Element | None | Any:
        """What keys and typing reach: `type #N`'s element, else the focused element (UNKNOWN when not reported)."""
        if isinstance(self.cmd, c.ElementType):
            return self.element()
        if isinstance(self.cmd, (c.Type, c.Press, c.Hold)):
            return self.situation.focused()
        return None

    def focus_press(self) -> Element | None | Any:
        """The focused element that Enter or Space presses, when this line presses one; None otherwise."""
        if not self.presses_focus():
            return None
        target = self.keyboard_target()
        if target is UNKNOWN or target is None:
            return target
        return target if role_kind(target) in (CONTROL, CHECK) else None

    def pressed_targets(self) -> list[Element]:
        """Every element this line presses: button presses, and a focused control Enter or Space presses."""
        out = self.presses()
        focus = self.focus_press()
        if isinstance(focus, Element) and focus not in out:
            out.append(focus)
        return out

    def shell_place(self) -> bool:
        """What it types into runs shell text: a terminal, a run dialog, or an unknown focus."""
        target = self.keyboard_target()
        if target is None:
            return False
        if target is UNKNOWN:
            return True
        kind = role_kind(target)
        return kind == TERMINAL or (kind in (LINE, SEARCH, "unknown")
                                    and str(self.situation.app or "").strip().lower() in RUN_DIALOGS)

    def added(self) -> str | None:
        """What this line adds to the typed line of its target (\\b for a Backspace), or None when it adds nothing
        it can name (`TypedLine.after`)."""
        if self.text is not None:
            return None if self.keys & keytable.CHORD_MODIFIERS else self.text
        if isinstance(self.cmd, c.Press) and not self.chord():
            keys = [k for k in self.cmd.keys if not keytable.lookup(k).modifier]
            if len(keys) == 1:
                k = keys[0]
                if k == "space":
                    return " "
                if k == "backspace":
                    return "\b"
                if keytable.lookup(k).kind == "character" and len(k) == 1:
                    shifted = "shift" in self.down()                # shift pressed or held
                    return k.upper() if shifted and k.isalpha() else (None if shifted else k)
        return None

    def submitted(self) -> list[TypedLine]:
        """Every line a Return of this line runs in its target (`walk`), with whether each is fully known."""
        add = self.added()
        if add is not None:
            return walk(self.typed, add)[0]
        return walk(self.typed, "\n")[0] if self.enters_line() else []

    def gets_next(self) -> bool:
        """ctrl+o in a shell place (bash's operate-and-get-next): it runs the line and puts the next history entry
        at the prompt, whose text Scout never sees."""
        if not self.shell_place():
            return False
        if self.text is not None:
            return "ctrl" in self.keys and any(self.keys | {typed_key(ch)} >= ch_ for ch in self.text
                                               for ch_ in SHELL_RETURN_CHORDS)
        down = self.pressed() | (self.keys & {"ctrl"}) if self.pressed() else frozenset()
        return any(ch <= down for ch in SHELL_RETURN_CHORDS)

    def line_after(self) -> TypedLine:
        """The typed line of this line's target once it ran (unknown after ctrl+o: `gets_next`)."""
        if self.gets_next():
            return TypedLine("", False)
        add = self.added()
        if add is not None:
            return self.typed.after(add)
        if self.enters_line():
            return self.typed.after("\n")
        if any(ch <= self.down() for ch in CLEAR_LINE_CHORDS):
            return TypedLine()
        if self.pressed() or self.text is not None:
            return TypedLine(self.typed.text, False)        # an arrow, a history key, a paste, a chord
        return self.typed

    # -- for S4
    def passive(self) -> bool:
        """A pure field interaction: plain typing (no chord, no line break) or an unmodified key other than Enter
        and Space into a known text field, a click or `focus #N` on a text field (it only focuses it)."""
        target = self.keyboard_target()
        if self.text is not None:
            return (isinstance(target, Element) and role_kind(target) in TEXT_KINDS and not self.chord()
                    and "\n" not in self.text)
        if isinstance(self.cmd, (c.Press, c.Hold)):
            return (isinstance(target, Element) and role_kind(target) in TEXT_KINDS and not self.chord()
                    and not self.pressed_keys() & {"enter", "space"})
        if isinstance(self.cmd, c.ElementFocus):
            return all(role_kind(e) in TEXT_KINDS for e in self.elements_of())
        if isinstance(self.cmd, (c.Click, c.ElementPress)):
            hit = self.presses()
            return bool(hit) and all(role_kind(t) in TEXT_KINDS for t in hit)
        return False

    def targets_for_action(self) -> list[Element]:
        out = self.pressed_targets()
        target = self.keyboard_target()
        if isinstance(target, Element) and target not in out:
            out.append(target)
        return out

    def action(self) -> Action:
        """The S4 Action for this line: a summary (never typed text), the page's address, every name of what it
        lands on, and whether the frame is a payment or identity page (the element table, R0). A document, an
        editor or a terminal is judged without its name (that is its title: a document called "Payment plan" is
        no payment, as a window's title is none)."""
        targets = self.targets_for_action()
        titled = (DOCUMENT, TERMINAL)                   # their name is a title: the person sees it as the app
        on = ", ".join(t.role if role_kind(t) in titled else describe(t) for t in targets)
        # The app or window title is not part of what S4 reads (the browser tools do not read a page's title
        # either): a window named "Payments" does not make every keystroke a payment. The record keeps it.
        summary = f"{self.cmd.shown()}" + (f" on {on}" if on else "")
        keep = [t for t in targets if role_kind(t) not in titled]
        names = tuple(dict.fromkeys(n for t in keep for n in names_of(t)))
        pay, ident = self.situation.page_facts()
        action = Action(summary=summary, url=self.situation.url, names=names, page_payment=pay, page_identity=ident)
        return passive(action) if self.passive() else action

    @property
    def acting(self) -> bool:
        """It acts on the screen (pointer presses, keys, typing, element actions): what a CAPTCHA on screen stops."""
        return isinstance(self.cmd, (c.Click, c.Double, c.Drag, c.Type, c.Press, c.Hold, c.HoldMouse,
                                     c.ElementPress, c.ElementType, c.ElementFocus)) or self.releases_button()

    def touches(self) -> bool:
        """It presses, types or puts a key down (what S4 may judge); moves, waits and reading do not."""
        return bool(self.press_sites() or self.text is not None or self.pressed()
                    or isinstance(self.cmd, c.ElementFocus))


# ======================================================================================================== rules
def _r_shell(line: Line) -> str | None:
    if not line.shell_place():
        return None
    add = line.added()
    if line.text is not None:
        hit = shell_danger(line.text)
        if hit:
            return f"dangerous shell text: {danger_reason(hit, line.text)}"
    lines = line.submitted()
    if add is not None:
        lines.append(line.typed.after(add))                    # the line as it grows
        if "\n" in add:
            lines.append(TypedLine(line.typed.text + add))     # and the whole text at once (a pipe at a line end)
    hit = next(((h, t.text) for t in lines for h in [shell_danger(t.text)] if h), None)
    if hit:
        return f"dangerous shell text: {danger_reason(*hit)} (the whole typed line)"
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
    if line.enters_text() and not isinstance(cmd, c.ElementType) and line.keyboard_target() is UNKNOWN:
        if line.situation.passwords():
            return "the focus is unknown and a password field is on the screen: only sign_in fills one"
        if line.situation.readable and not line.situation.complete:
            return ("the focus is unknown and the element table is incomplete (a password field may have the "
                    "focus): look again, or type into a field by its #N")
    for el in line.pressed_targets():
        if password_field(el):
            return f"{describe(el)} is a password field: only sign_in fills one, from the vault"
        if reveals_password(el):
            return f"{describe(el)} would show a password on the screen: Scout never reads one"
    return None


def _r_unreadable(line: Line) -> str | None:
    if not line.situation.readable and (line.touches() or line.enters_text() or line.releases_button()):
        return "the element table could not be read; look again"
    return None


def _r_no_pointer(line: Line) -> str | None:
    if isinstance(line.cmd, (c.HoldMouse, c.ReleaseMouse)) and line.pointer is None:
        return "where the pointer is is not known in this turn: move first"
    if isinstance(line.cmd, c.HoldMouse) and line.situation.pointer_allowed is not None:
        if line.situation.free_spot(line.pointer) is None:
            return "no blank spot inside the app to let go if the hold is cancelled: use click or drag"
    return None


def _r_shell_keys(line: Line) -> str | None:
    """Keys whose text the typed line cannot follow, in a shell place: a held key that enters text or a line (it
    repeats unseen), and shift with a character that is not a letter (which one depends on the layout)."""
    if not line.shell_place():
        return None
    cmd = line.cmd
    if isinstance(cmd, c.Hold) and (line.enters_text() or line.enters_line() or cmd.key == "enter"):
        return "holding a key that types into a terminal is refused: use type"
    shifted = "shift" in (line.down() if line.pressed() else line.keys) and not line.chord()
    if shifted and isinstance(cmd, c.Press) and any(
            keytable.lookup(k).kind == "character" and not k.isalpha() for k in line.pressed_keys()):
        return "shift with a key that is not a letter is refused in a terminal: use type"
    if shifted and line.text is not None and any(not ch.isalpha() for ch in line.text):
        return "typing under a held shift is refused in a terminal: let go of shift and use type"
    return None


def _r_typed_tab(line: Line) -> str | None:
    if line.text is None or "\t" not in line.text:
        return None
    target = line.keyboard_target()
    if isinstance(target, Element) and role_kind(target) in (DOCUMENT, TERMINAL):
        return None
    return "a Tab inside typed text moves the focus: press tab on its own line"


def _r_captcha(line: Line) -> str | None:
    if line.situation.captcha and line.acting:
        return "a CAPTCHA or bot check is on screen: Scout never solves one"
    targets = line.pressed_targets()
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
    app = [line.situation.app] if line.situation.app else []
    hit = next((t for t in line.pressed_targets()
                if cookie_accept("", "", names_of(t), [*app, *line.situation.around(t)])), None)
    if hit is not None:
        return f"{describe(hit)} accepts cookies or tracking: Scout never accepts them for the user"
    return None


def _r_payment(line: Line) -> str | None:
    if not line.touches():
        return None
    if line.pressed() and not line.chord() and line.pressed_keys() <= NAVIGATION_KEYS:
        return None                     # moving between fields, unmodified, commits nothing
    a = line.action()
    if needs_person(a):
        what = "identity" if (a.page_identity or any(approvals.identity_text(t) for t in a.texts())) else "payment"
        return f"a {what} action (the person decides, in every approval mode)"
    return None


def _r_risky(line: Line) -> str | None:
    hit = next((t for t in line.pressed_targets() if any(risky_name(n) for n in names_of(t))), None)
    if hit is not None:
        return f"the target is {describe(hit)}"
    return None


def _r_combo(line: Line) -> str | None:
    chords = []
    down = line.down()
    if down and (isinstance(line.cmd, c.Press) or any(not keytable.lookup(k).modifier for k in down)):
        chords.append(down)
    chords += line.typed_keys()
    target = line.keyboard_target()
    kind = role_kind(target) if isinstance(target, Element) else None
    for keys in chords:
        hit = combo_for(keys, line.situation.platform, kind)
        if hit is not None:
            return f"{hit.what}: {'+'.join(sorted(keys))}"
    return None


def _line_unchecked(line: Line) -> str | None:
    """Why a line a Return runs in a shell place is not fully known, or None."""
    if line.keyboard_target() is UNKNOWN:
        return "the focus is unknown, so the line Return runs is not known"
    if any(not t.known for t in line.submitted()):
        return "the line Return runs is not fully known (an arrow, history, a paste, completion or a very long line)"
    return None


def _r_destructive(line: Line) -> str | None:
    if line.situation.disposable or not line.enters_line() or not line.shell_place():
        return None
    hit = next((d for d in map(destructive, (t.text for t in line.submitted() if t.known)) if d), None)
    return f"the command {hit.reason}" if hit else None


def _r_unchecked_command(line: Line) -> str | None:
    if line.situation.disposable or not line.enters_line() or not line.shell_place():
        return None
    return _line_unchecked(line)


def _r_return(line: Line) -> str | None:
    if not line.enters_line():
        return None
    target = line.keyboard_target()
    if isinstance(target, Element) and role_kind(target) in (LINE, MESSAGE) and not line.shell_place():
        return f"Return in {describe(target)} may send or submit"
    return None


def _r_unknown_focus(line: Line) -> str | None:
    if not (line.presses_focus() or line.enters_line()):
        return None
    target = line.keyboard_target()
    if target is UNKNOWN or target is None or role_kind(target) in ("unknown", CONTAINER):
        return "the focused element is unknown"
    if isinstance(line.cmd, c.ElementType) and role_kind(target) not in TEXT_KINDS:
        return f"{describe(target)} is not a text field"
    return None


def _r_unknown_target(line: Line) -> str | None:
    for site in line.press_sites():
        if site is UNKNOWN:
            return "the element at the point is unknown (no element table, or the point is off the frame)"
        controls = [e for e in site if role_kind(e) in (CONTROL, CHECK, "unknown") and _role(e) not in NAMELESS_OK]
        if controls and not any(names_of(e) for e in controls):
            return f"the {describe(controls[0])} at the point has no name, so what it does is unknown"
    return None


def _r_escaped(line: Line) -> str | None:
    if line.text and line.shell_place() and spells_in_escapes(line.text):
        return "types text spelled in escape codes"
    return None


@dataclass(frozen=True)
class GateRule:
    name: str
    outcome: str                                   # DENIED or APPROVAL
    applies: Callable[[Line], str | None]          # the reason when it applies, else None
    gate: str | None = None                        # DENIED: the Q8 gate (a key of scout.hints.GATES); None: a
                                                   # refusal the model fixes itself (no hint)
    kind: str | None = None                        # APPROVAL: the S4 class the gate declares (Action.kind)
    doc: str = ""


GATE_RULES: tuple[GateRule, ...] = (
    GateRule("shell-danger", DENIED, _r_shell, "shell-danger",
             doc="dangerous shell text typed into a terminal, a run dialog or an unknown focus (SHELL_DANGER); the "
                 "whole typed line of the field each time it grows"),
    GateRule("password", DENIED, _r_password, "password",
             doc="typing into, pressing or focusing a password field, through any command, or text into an unknown "
                 "focus with a password field on screen or an incomplete element table"),
    GateRule("unreadable", DENIED, _r_unreadable,
             doc="any line that presses, types or puts a key down when the element table cannot be read (read "
                 "twice), in every mode: look again"),
    GateRule("no-pointer", DENIED, _r_no_pointer,
             doc="hold or release with no known pointer, or a local hold with nowhere to cancel"),
    GateRule("typed-tab", DENIED, _r_typed_tab,
             doc="a Tab inside typed text, except in a document, an editor or a terminal: press tab on its own line"),
    GateRule("shell-keys", DENIED, _r_shell_keys,
             doc="in a terminal, a run dialog or an unknown focus: a held key that enters text or a line, or shift "
                 "with a character that is not a letter: use type"),
    GateRule("captcha", DENIED, _r_captcha, "captcha", doc="any action on a CAPTCHA or bot check, or on a frame showing one"),
    GateRule("cookie", DENIED, _r_cookie, "cookie", doc="a cookie or tracking accept (the banner's own text read too)"),
    GateRule("payment-identity", APPROVAL, _r_payment, doc="a payment or identity action, or anything but a pure field "
             "interaction on a payment or identity page (the person, in every mode)"),
    GateRule("risky-target", APPROVAL, _r_risky, doc="a target named send, delete, credentials, sign …"),
    GateRule("key-combo", APPROVAL, _r_combo, doc="a shortcut that deletes, quits or closes, or sends (COMBOS)"),
    GateRule("destructive-command", APPROVAL, _r_destructive, kind="destructive-command",
             doc="Return runs a fully known terminal line that destroys work or stops the machine "
                 "(DESTRUCTIVE_COMMANDS), on a desktop that is not disposable (the person, in every mode)"),
    GateRule("unchecked-command", APPROVAL, _r_unchecked_command, kind="unchecked-command",
             doc="Return in a terminal, a run dialog or an unknown focus when the line is not fully known, on a "
                 "desktop that is not disposable (the person, in every mode)"),
    GateRule("return-sends", APPROVAL, _r_return, doc="Return or a typed line break in a message box or a form field"),
    GateRule("unknown-focus", APPROVAL, _r_unknown_focus, doc="Enter, Space, a typed space or line break with the "
             "focus unknown (fail closed)"),
    GateRule("unknown-target", APPROVAL, _r_unknown_target, doc="a pointer press off the frame, or on a control "
             "with no name (fail closed)"),
    GateRule("escaped-text", APPROVAL, _r_escaped, doc="shell text that spells letters in escape codes"),
)


@dataclass(frozen=True)
class Verdict:
    """The gate's answer for one line. `action` is the S4 Action for an approval; `cls` its class
    (`approvals.classify`): payment, identity, unchecked-command or irreversible, or for a denial or an allowed
    line the rule's name."""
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
    app = line.situation.app
    for rule in GATE_RULES:
        reason = rule.applies(line)
        if reason is None:
            continue
        if rule.outcome == DENIED:
            return Verdict(cmd.line, cmd.shown(), DENIED, rule.name, reason, rule.gate, None, rule.name, app)
        action = line.action()
        action = dataclasses.replace(action, summary=f"{action.summary} ({reason})", kind=rule.kind or action.kind)
        return Verdict(cmd.line, cmd.shown(), APPROVAL, rule.name, reason, None, action,
                       approvals.classify(action).name, app)
    return Verdict(cmd.line, cmd.shown(), ALLOWED, ALLOWED, app=app)


# ==================================================================================================== the gate
@dataclass
class Ruling:
    """What became of one line: its verdict, what the approval policy decided (for an approval), and whether it
    may run."""
    verdict: Verdict
    runs: bool
    how: str = ""                  # "not needed", "auto", "human", or why it was refused
    gate: str | None = None        # the Q8 gate of a denial (the gate's own, or the approval policy's)

    def record(self) -> dict:
        """The decision as it is kept (Q8 / the task record): never typed text."""
        v = self.verdict
        return {"line": v.line, "command": v.shown, "outcome": v.outcome, "rule": v.rule, "class": v.cls,
                "reason": v.reason, "decision": "run" if self.runs else "refused", "how": self.how,
                "gate": self.gate, "app": v.app}


class Gate:
    """Judges one line at a time, just before it runs (`Driver`), and keeps what lasts between lines and turns:
    the typed line of each field. Held keys, buttons and the pointer are read from the executor (`ev.Held`)."""

    def __init__(self) -> None:
        self.typed: dict[Any, TypedLine] = {}
        self.owners: dict[Any, Any] = {}           # a terminal's typed line → the element it was typed through
        self.last_terminal: Any = None             # the key of the terminal line written last

    def typed_line(self, target: Any, situation: Situation) -> TypedLine:
        """The typed line of a keyboard target. A terminal's is unknown (its text kept, for the deny check) when
        its identity moved: another element than the one it was typed through, or the app's own name missing now
        and known before, or the other way round (one read of the windows failed): never a fresh empty line that
        would let the rest of a command through as known."""
        key = _focus_key(target, situation)
        got = self.typed.get(key)
        if not (isinstance(key, tuple) and key[0] == "terminal"):
            return got or TypedLine()
        if got is not None:
            return got if self.owners.get(key) == _owner(target) else TypedLine(got.text, False)
        last = self.typed.get(self.last_terminal)
        if last is not None and not (key[1] and self.last_terminal[1]):
            return TypedLine(last.text, False)
        return TypedLine()

    def _store(self, key: Any, target: Any, typed: TypedLine) -> None:
        self.typed[key] = typed
        if isinstance(key, tuple) and key[0] == "terminal":
            self.owners[key] = _owner(target)
            self.last_terminal = key

    def line(self, cmd: c.Command, situation: Situation, held: ev.Held | None = None) -> Line:
        held = held or ev.Held()
        target = Line(cmd, situation).keyboard_target()
        return Line(cmd, situation, frozenset(held.keys), frozenset(held.buttons), held.pointer,
                    self.typed_line(target, situation))

    def judge(self, cmd: c.Command, situation: Situation, held: ev.Held | None = None) -> Verdict:
        return judge(self.line(cmd, situation, held))

    def decide(self, cmd: c.Command, situation: Situation, policy: ApprovalPolicy, *, held: ev.Held | None = None,
               ask_human: Callable[[str], bool] = lambda summary: False,
               on_denial: Callable[..., Any] | None = None,
               review: Callable[[Line, Verdict], str | None] | None = None) -> Ruling:
        """Judge one line and, for an approval, ask the approval policy. Every denial becomes a Q8 hint through
        `on_denial(gate, refused, url=)`; the refused text is the line as shown, never typed text.

        `review(line, verdict)` (C7's risk question) is asked of a line that is not denied; what it answers can only
        add (`escalate`): "payment" or "identity" go to the person in every mode, "person" asks the person (a
        malformed answer), "irreversible" makes an allowed line an approval; None or anything else changes
        nothing."""
        v = self.judge(cmd, situation, held)
        if review is not None and v.outcome != DENIED:
            line = self.line(cmd, situation, held)
            try:
                v = escalate(line, v, review(line, v))
            except Exception:  # noqa: BLE001 - a review that fails asks the person: never less than the gate
                v = escalate(line, v, "person")
        if v.outcome == ALLOWED:
            return Ruling(v, True, "not needed")
        if v.outcome == DENIED:
            _tell(on_denial, v.gate, f"{v.shown} ({v.reason})", situation.url)
            return Ruling(v, False, f"{'denied' if v.gate else 'refused'}: {v.reason}", v.gate)
        d = policy.decide(v.action, ask_human=_with_app(ask_human, v.app))
        v = dataclasses.replace(v, cls=d.cls)
        if d.approved:
            return Ruling(v, True, d.how)
        if d.gate:
            _tell(on_denial, d.gate, f"{v.shown} ({v.reason})", situation.url)
        return Ruling(v, False, d.how, d.gate)

    def unchanged(self, cmd: c.Command, before: Situation, now: Situation, held: ev.Held | None = None) -> bool:
        """Whether a line judged on `before` gets the same answer on `now` (read once the person answered): the
        same rule and class, the same action, the same elements under every press site and the same focus."""
        a, b = self.line(cmd, before, held), self.line(cmd, now, held)
        va, vb = judge(a), judge(b)
        if (va.outcome, va.rule, va.cls, va.action) != (vb.outcome, vb.rule, vb.cls, vb.action):
            return False
        sites_a, sites_b = a.press_sites(), b.press_sites()
        if len(sites_a) != len(sites_b) or not all(_same_site(x, y) for x, y in zip(sites_a, sites_b)):
            return False
        return _same_site([a.keyboard_target()], [b.keyboard_target()]) and _same_site(
            [before.focused()], [now.focused()])

    def ran(self, cmd: c.Command, situation: Situation, held: ev.Held | None = None, *, ok: bool = True) -> None:
        """A line ran (`ok`) or failed part way: the typed line of its target moves on, or becomes unknown. A middle
        button that goes down or up on a field (a click, a hold, a release, `release all` while it is held: by the
        held buttons before the line and where the pointer is) pastes there."""
        line = self.line(cmd, situation, held)
        buttons = {getattr(cmd, "button", None)}
        if isinstance(cmd, c.Release) and cmd.key == "all":
            buttons = set(line.buttons)
        if "middle" in buttons:
            for el in line.presses():
                self._store(_focus_key(el, situation), el, TypedLine(self.typed_line(el, situation).text, False))
        target = line.keyboard_target()
        if target is None:
            return
        self._store(_focus_key(target, situation), target,
                    line.line_after() if ok else TypedLine(line.typed.text, False))


# What a review (C7's risk question) may add to a verdict: each answer and how the line's action is marked for S4.
ESCALATIONS: dict[str, Callable[[Action], Action]] = {
    "payment": lambda a: dataclasses.replace(a, page_payment=True),
    "identity": lambda a: dataclasses.replace(a, page_identity=True),
    "person": lambda a: dataclasses.replace(a, kind="risk-unclear"),
    "irreversible": lambda a: a,
}
_RANK = {"irreversible": 0, "person": 1, "identity": 2, "payment": 2}


def escalate(line: Line, v: Verdict, answer: str | None) -> Verdict:
    """The verdict with a review's answer added: only ever a question more, never one less. "irreversible" turns
    an allowed line into an approval (S4's class for its mode decides); "person" asks the person (denied in deny
    mode); "payment" and "identity" go to the person in every mode. A denied line stays denied."""
    if v.outcome == DENIED or answer not in ESCALATIONS:
        return v
    if v.outcome == APPROVAL and v.action is not None:
        if answer == "irreversible" or approvals.needs_person(v.action):
            return v                    # already an approval at least as strict
        base = v.action
    else:
        base = line.action()
    why = f"the risk question answered {answer}"
    action = ESCALATIONS[answer](dataclasses.replace(base, summary=f"{line.action().summary} ({why})"))
    return Verdict(v.line, v.shown, APPROVAL, v.rule if v.outcome == APPROVAL else "risk-question",
                   f"{v.reason}; {why}" if v.reason else why, None, action, approvals.classify(action).name, v.app)


def _same_site(a: Any, b: Any) -> bool:
    """Two press sites (or targets) are the same: both unknown, or the same elements one for one (`Element.same`)."""
    if a is UNKNOWN or b is UNKNOWN:
        return a is b
    a, b = list(a), list(b)
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        if x is UNKNOWN or y is UNKNOWN or x is None or y is None:
            if x is not y:
                return False
        elif not (isinstance(x, Element) and isinstance(y, Element) and x.same(y) and x.focused == y.focused):
            return False
    return True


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
