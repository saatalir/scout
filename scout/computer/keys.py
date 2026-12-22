"""V2 C1 — key names: one table, `KEYS`, of every key a command line may name, with its aliases and its name on
each platform.

Ported from Freefall's `src/freefall/act/keys.py` (https://github.com/walidboulanouar/freefall, MIT licence; see
LICENSES/freefall-MIT.txt), redesigned for Scout: Freefall maps names to macOS key codes; Scout keeps one
platform-neutral name per key and says, per platform, what that key is called there (`Key.on`). `cmd` is the
macOS Command key and the Super key on Linux; `alt` is Option on macOS. A backend (C4, C11, C12) turns a planned
key into its own name with `platform_name(key, platform)`; nothing else in Scout knows a platform's key names.

A new key or alias is one entry (or one more alias) in `KEYS`. A new platform is one name in `PLATFORMS` and its
entry in each key's `on`; `test_every_key_names_every_platform` checks that none is forgotten. A key that does not
exist on a platform says so with `None` there (the backend then refuses it with the reason).

Chords (`ctrl+shift+t`) are modifiers followed by at most one other key, each named once. An unknown name is
refused with the nearest known names.
"""

from __future__ import annotations

import difflib
import re
import string
from dataclasses import dataclass, field

PLATFORMS = ("linux", "macos")        # linux: X11 keysym names (XTest, xdotool); macos: Freefall's Quartz key names
KINDS = ("modifier", "function", "arrow", "named", "character")


class KeyNameError(ValueError):
    """An unknown key or a malformed chord; the message names the key and the nearest known names."""


@dataclass(frozen=True)
class Key:
    name: str                                   # the platform-neutral name, as planned events carry it
    kind: str                                   # one of KINDS
    on: dict[str, str | None] = field(compare=False)    # platform -> that platform's name; None: no such key there
    aliases: tuple[str, ...] = ()
    submits: bool = False                       # pressing it may submit (Enter): C3 treats it as submit-like

    @property
    def modifier(self) -> bool:
        return self.kind == "modifier"


def _same(name: str, linux: str | None = None) -> dict[str, str | None]:
    return {"linux": linux or name, "macos": name}


_NAMED: list[Key] = [
    # modifiers
    Key("ctrl", "modifier", {"linux": "Control_L", "macos": "control"}, ("control", "ctl", "⌃")),
    Key("shift", "modifier", {"linux": "Shift_L", "macos": "shift"}, ("⇧",)),
    Key("alt", "modifier", {"linux": "Alt_L", "macos": "option"}, ("option", "opt", "⌥")),
    Key("cmd", "modifier", {"linux": "Super_L", "macos": "cmd"},
        ("command", "super", "meta", "win", "windows", "⌘")),
    # named keys
    Key("enter", "named", {"linux": "Return", "macos": "return"}, ("return", "ret", "↩", "⏎"), submits=True),
    Key("tab", "named", {"linux": "Tab", "macos": "tab"}, ("⇥",)),
    Key("space", "named", {"linux": "space", "macos": "space"}, ("spacebar", "␣")),
    Key("escape", "named", {"linux": "Escape", "macos": "escape"}, ("esc",)),
    Key("backspace", "named", {"linux": "BackSpace", "macos": "delete"}, ("bksp", "⌫")),
    Key("delete", "named", {"linux": "Delete", "macos": "forwarddelete"}, ("del", "forwarddelete", "⌦")),
    Key("home", "named", {"linux": "Home", "macos": "home"}),
    Key("end", "named", {"linux": "End", "macos": "end"}),
    Key("pageup", "named", {"linux": "Prior", "macos": "pageup"}, ("pgup", "page_up")),
    Key("pagedown", "named", {"linux": "Next", "macos": "pagedown"}, ("pgdn", "page_down")),
    Key("insert", "named", {"linux": "Insert", "macos": None}, ("ins",)),
    # arrows
    Key("up", "arrow", {"linux": "Up", "macos": "up"}, ("arrowup", "uparrow", "↑")),
    Key("down", "arrow", {"linux": "Down", "macos": "down"}, ("arrowdown", "downarrow", "↓")),
    Key("left", "arrow", {"linux": "Left", "macos": "left"}, ("arrowleft", "leftarrow", "←")),
    Key("right", "arrow", {"linux": "Right", "macos": "right"}, ("arrowright", "rightarrow", "→")),
]
_FUNCTION = [Key(f"f{n}", "function", {"linux": f"F{n}", "macos": f"f{n}"}) for n in range(1, 13)]
_LETTERS = [Key(c, "character", _same(c)) for c in string.ascii_lowercase + string.digits]
# Punctuation: the character, its X11 keysym, and the words models write for it.
_PUNCTUATION = [
    Key("-", "character", _same("-", "minus"), ("minus", "hyphen", "dash")),
    Key("=", "character", _same("=", "equal"), ("equal", "equals")),
    Key("+", "character", _same("+", "plus"), ("plus",)),
    Key("[", "character", _same("[", "bracketleft"), ("bracketleft", "leftbracket")),
    Key("]", "character", _same("]", "bracketright"), ("bracketright", "rightbracket")),
    Key(";", "character", _same(";", "semicolon"), ("semicolon",)),
    Key("'", "character", _same("'", "apostrophe"), ("apostrophe", "quote")),
    Key(",", "character", _same(",", "comma"), ("comma",)),
    Key(".", "character", _same(".", "period"), ("period", "dot")),
    Key("/", "character", _same("/", "slash"), ("slash",)),
    Key("\\", "character", _same("\\", "backslash"), ("backslash",)),
    Key("`", "character", _same("`", "grave"), ("grave", "backtick")),
]

KEYS: tuple[Key, ...] = tuple(_NAMED + _FUNCTION + _LETTERS + _PUNCTUATION)

_BY_NAME: dict[str, Key] = {}
for _k in KEYS:
    for _n in (_k.name, *_k.aliases):
        if _n.lower() in _BY_NAME:
            raise RuntimeError(f"key name {_n!r} is in KEYS twice")      # the table is wrong, not the input
        _BY_NAME[_n.lower()] = _k


def known_names() -> list[str]:
    """Every name and alias, for messages."""
    return sorted(_BY_NAME)


def nearest(name: str, n: int = 3) -> list[str]:
    """The known names closest to `name` (for a refusal)."""
    return difflib.get_close_matches(name.lower(), [k for k in _BY_NAME if len(k) > 1] or [], n=n, cutoff=0.5)


def _unknown(name: str) -> KeyNameError:
    near = nearest(name)
    hint = f"; did you mean {', '.join(near)}?" if near else "; keys are names like enter, tab, ctrl, f5, a"
    return KeyNameError(f"unknown key {name!r}{hint}")


def lookup(name: str) -> Key:
    """The key called `name` (any case, any alias); KeyNameError with the nearest names when there is none.

    Case is folded for ASCII names only: a name with any other character must be exactly an entry of the table
    (the symbols ⌘, ⌥, ↑ …), so no Unicode look-alike (the Kelvin sign for k, a full-width letter) is read as a
    key."""
    text = str(name).strip()
    if not text:
        raise KeyNameError("a key name is missing")
    key = _BY_NAME.get(text.lower()) if text.isascii() else _BY_NAME.get(text)
    if key is None:
        raise _unknown(text)
    return key


_AROUND_PLUS = re.compile(r"\s*\+\s*")


def parse_chord(text: str) -> tuple[Key, ...]:
    """`ctrl+shift+t`, `ctrl + t`, `cmd++` (cmd and "+"), `enter` → the keys in press order.

    A chord is modifiers followed by at most one other key; no key twice. Spaces are allowed only around a `+`:
    a space left inside a part is refused, so `d e l` or `f 4` are never glued into `del` or `f4`."""
    text = str(text).strip()
    t = _AROUND_PLUS.sub("+", text)
    if not t:
        raise KeyNameError("a key name is missing")
    if any(ch.isspace() for ch in t):
        raise KeyNameError(f"{text!r} has a space inside a key name; write a chord as ctrl+shift+t, one key per "
                           "part")
    if t == "+":
        parts = ["+"]
    else:
        parts = t.split("+")
        if t.endswith("++"):
            parts = parts[:-2] + ["+"]
        if any(p == "" for p in parts):
            raise KeyNameError(f"{text!r} has an empty key in it; write a chord as ctrl+shift+t")
    keys = tuple(lookup(p) for p in parts)
    if len({k.name for k in keys}) != len(keys):
        raise KeyNameError(f"{text!r} names a key twice")
    others = [k for k in keys if not k.modifier]
    if len(others) > 1 or (others and keys[-1] is not others[0]):
        raise KeyNameError(f"{text!r} is not a chord: modifiers (ctrl, shift, alt, cmd) first, then one key, "
                        "as in ctrl+shift+t; press one key per line for a sequence")
    return keys


def platform_name(key: str, platform: str) -> str | None:
    """What the platform calls the key named `key` (a planned event's key); None when it has no such key.
    An unknown platform is a ValueError naming the known ones."""
    if platform not in PLATFORMS:
        raise ValueError(f"unknown platform {platform!r}; the key table knows {', '.join(PLATFORMS)}")
    return lookup(key).on.get(platform)


# What makes a key line a shortcut rather than input: a modifier other than shift down with it.
CHORD_MODIFIERS = frozenset({"ctrl", "alt", "cmd"})
# Chords that paste (the clipboard goes into what has focus, as typing would).
PASTE_CHORDS = (frozenset({"ctrl", "v"}), frozenset({"cmd", "v"}), frozenset({"shift", "insert"}),
                frozenset({"ctrl", "shift", "v"}), frozenset({"cmd", "shift", "v"}), frozenset({"cmd", "alt", "shift", "v"}))


def enters_text(names) -> bool:
    """Whether keys down together put text into what has focus: a paste chord, or a character key or Space with
    no modifier but shift (C3 and the executor check these as they check `type`)."""
    down = frozenset(names)
    if any(p <= down for p in PASTE_CHORDS):
        return True
    if down & CHORD_MODIFIERS:
        return False
    return any(k == "space" or lookup(k).kind == "character" for k in down)
