"""V2 C12 — a person's own Mac: `LocalMacBackend`, in this process, on this Mac's session.

The same contract as C11's Linux desktop (scout/computer/local.py's `LocalBackend` holds what they share; it is
never `disposable`: an unchecked or destructive terminal command asks the person):

- **Bound to one app** (scout/computer/binding.py) by pid and process start time (libproc's `proc_pidinfo`: a reused
  pid has another start time) and by window (`CGWindowListCopyWindowInfo`, front to back, turned bottom to top). A
  frame is composited from the bound app's own windows only (`CAPTURES`: ScreenCaptureKit with a filter that holds
  only them, else Quartz's `CGWindowListCreateImageFromArray`): another app's pixels are never even read; then
  everything outside what the binding keeps is blacked out (C11's `mask_rgb`). While the app is in front its menu
  bar's titles are shown and listed too, never the Apple menu (Shut Down, Log Out, System Settings: not the app's).
  Only the main display is used; a window on another display shows nothing and takes nothing.
- **Retina.** Windows, the binding and every event are in points (Quartz's global coordinates); a frame and the
  element table are in the display's own pixels (`Frame.scale`, `Mapping.scale`: 2 on a Retina display).
- **The element table** from the Accessibility API (`AXUIElement` of the bound pid only): role (`MAC_ROLES`, AX roles
  read as the gate's role names), name, value (text fields only), enabled, focused, rectangle; an
  `AXSecureTextField` is a password field: its value is never read and nothing under it is walked.
- **Elements only by default**: `AXPress`, `AXFocused`, `AXSelectedText` / `AXValue` for text. Real Quartz events
  (`CGEventPost`) only with `SCOUT_COMPUTER_DRIVE=yes`, each tagged with `SCOUT_TAG` in `kCGEventSourceUserData`;
  macOS's own shortcuts (`SYSTEM_SHORTCUTS`: Spotlight, the app switcher, Force Quit, Mission Control, log out …)
  are refused before anything is sent, since a key goes wherever macOS sends it, not to a point inside the app.
- **The person comes first**: a listen-only event tap (`CGEventTapCreate` with `kCGEventTapOptionListenOnly`:
  `TapSource`) feeds C11's `PersonMonitor`; Scout's tagged events are its own. Their input pauses Scout (what it holds
  is let go), idle resumes, Escape twice stops the run (C10).
- **Permissions** (`PERMISSIONS`): Accessibility, Screen Recording and Input Monitoring, each read by its preflight
  call (`AXIsProcessTrusted`, `CGPreflightScreenCaptureAccess`, `CGPreflightListenEventAccess`), which never shows a
  prompt; Scout never asks macOS for them (no `CGRequest…`, no prompting option). Without all three Scout does not
  use the desktop and says which is missing and where to grant it, for the app that runs Scout.

The macOS libraries (PyObjC: Quartz, ApplicationServices, AppKit; ScreenCaptureKit when there) are an optional extra,
`pip install -e '.[mac]'`, imported only when this backend connects (`LIBRARIES`).

Ported in design from Freefall (https://github.com/walidboulanouar/freefall at 67d3757, MIT licence; see
LICENSES/freefall-MIT.txt): `act/quartz.py` (CGEvent posting, the user-data tag, modifier flags, Unicode typing),
`act/ax.py` (AX attributes, AXValue points and sizes, AXPress, AXIsProcessTrusted), `capture/backends.py`
(ScreenCaptureKit with a content filter, a CGImage's bytes), `act/interrupt.py` (the listen-only tap, re-enabling a
tap the system disabled, Escape's key code), `safety/killswitch.py` (Escape twice), `act/keys.py` (the ANSI key codes)
and `cli.py` (the permission panes, the app that holds the terminal's permissions).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import importlib
import math
import os
import struct
import sys
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Callable

from . import binding as bnd
from . import events as ev
from . import keys as keytable
from . import person
from .backend import CHANGED, Element, Frame, Result
from .local import (UNKNOWN_FOCUS, Check, Cut, LocalBackend, LocalError, Refused, Unsure, ancestors,  # noqa: F401
                    drive_enabled, host_pids)

SCOUT_TAG = 0x5C0D7A6C          # in kCGEventSourceUserData of every event Scout posts: the tap knows them as its own
EXTRA = "mac"
INSTALL = "pip install -e '.[mac]'"
SETTINGS_PATH = "System Settings > Privacy & Security"
GONE = "the element is no longer on the screen; read the table again"

# Walk limits (as desk-helper's, C4)
MAX_NODES = 3000
MAX_DEPTH = 48
MAX_TEXT = 500
MAX_NAME = 200
MAX_ELEMENTS = 150
WALK_SECONDS = 4.0
AX_CALL_SECONDS = 1.5           # one accessibility call (AXUIElementSetMessagingTimeout)
AX_CANNOT_COMPLETE = -25204     # kAXErrorCannotComplete: no answer in time (the action may still have run)
CAPTURE_SECONDS = 5.0
MENU_BAR_LEVEL = 24             # kCGMainMenuWindowLevel: a window of another app above it covers the menu bar

PRESS_ACTIONS = ("AXPress", "AXConfirm", "AXPick", "AXOpen")      # in this order; never AXShowMenu or anything else


# ------------------------------------------------------------------------------------------------ libraries
@dataclass(frozen=True)
class Library:
    module: str
    package: str
    meaning: str
    required: bool = True


LIBRARIES: tuple[Library, ...] = (
    Library("Quartz", "pyobjc-framework-Quartz", "the windows, the frames, Quartz events and the input tap"),
    Library("ApplicationServices", "pyobjc-framework-ApplicationServices",
            "the Accessibility API (the element table, pressing and typing into elements)"),
    Library("AppKit", "pyobjc-framework-Cocoa", "the app in front and the apps' names"),
    Library("ScreenCaptureKit", "pyobjc-framework-ScreenCaptureKit",
            "capture through ScreenCaptureKit (macOS 14 and later; Quartz's capture is used without it)", False),
)


def missing_fix(lib: Library) -> str:
    return (f"install the macOS extra in Scout's virtualenv: `{INSTALL}` (it brings {lib.package}; or "
            f"`pip install {lib.package}`)")


def imported(name: str) -> Any:
    """A macOS library, or LocalError with the install command."""
    lib = next((x for x in LIBRARIES if x.module == name), Library(name, name, ""))
    try:
        mod = importlib.import_module(name)
        if mod is None:
            raise ImportError(f"{name} is blocked")
        return mod
    except ImportError as e:
        raise LocalError(f"{lib.package} is missing ({e})", missing_fix(lib)) from None


def session_problem(platform: str | None = None) -> LocalError | None:
    plat = platform or sys.platform
    if not plat.startswith("darwin"):
        return LocalError(f"the Mac desktop is macOS's; this machine is {plat}",
                          "on Linux, --desktop local uses the X11 backend (scout/computer/local_x11.py)")
    return None


# ------------------------------------------------------------------------------------------------ permissions
@dataclass(frozen=True)
class Permission:
    """One macOS permission Scout needs: its pane in System Settings, the anchor that opens it, what it is for, and
    the method of a grants object that reads it (a preflight call: never a prompt)."""
    name: str
    pane: str
    anchor: str
    needed_for: str
    check: str


PERMISSIONS: tuple[Permission, ...] = (
    Permission("accessibility", "Accessibility", "Privacy_Accessibility",
               "the element table, pressing and typing into elements, and (with SCOUT_COMPUTER_DRIVE=yes) posting "
               "events", "accessibility"),
    Permission("screen-recording", "Screen & System Audio Recording (Screen Recording before macOS 15)",
               "Privacy_ScreenCapture", "the frames of the app Scout works in, and the windows' titles",
               "screen_recording"),
    Permission("input-monitoring", "Input Monitoring", "Privacy_ListenEvent",
               "your own keyboard and mouse pausing Scout, and Escape twice stopping it", "input_monitoring"),
)

HOST_APPS = {                                   # TERM_PROGRAM → the app that holds the terminal's permissions
    "Apple_Terminal": "Terminal", "iTerm.app": "iTerm", "vscode": "Visual Studio Code (or Cursor)",
    "WezTerm": "WezTerm", "ghostty": "Ghostty", "WarpTerminal": "Warp", "tmux": "the terminal app tmux runs in",
}


HOST_BUNDLES: dict[str, tuple[str, ...]] = {   # TERM_PROGRAM → the bundles of the apps it can be
    "Apple_Terminal": ("com.apple.Terminal",), "iTerm.app": ("com.googlecode.iterm2",),
    "vscode": ("com.microsoft.VSCode", "com.microsoft.VSCodeInsiders", "com.vscodium", "com.todesktop.230313mzl4w4u92"),
    "WezTerm": ("com.github.wez.wezterm",), "ghostty": ("com.mitchellh.ghostty",),
    "WarpTerminal": ("dev.warp.Warp-Stable",),
}


def host_app(environ: dict | None = None) -> str:
    """The app whose permissions this process has (the terminal or IDE Scout runs in), in plain words."""
    env = os.environ if environ is None else environ
    term = str(env.get("TERM_PROGRAM", ""))
    return HOST_APPS.get(term, term or "the app you run Scout from (Terminal, iTerm, your IDE)")


def host_bundle(environ: dict | None = None) -> str | None:
    """The bundle id of the app Scout runs in (macOS sets __CFBundleIdentifier for its processes)."""
    env = os.environ if environ is None else environ
    return str(env.get("__CFBundleIdentifier") or "") or None


def permission_fix(p: Permission, environ: dict | None = None) -> str:
    host = host_app(environ)
    return (f"open {SETTINGS_PATH} > {p.pane}, turn on {host} (the app that runs Scout), then quit and reopen it "
            f"(`open \"x-apple.systempreferences:com.apple.preference.security?{p.anchor}\"` opens that pane); "
            "Scout never asks macOS for it itself")


def missing_permissions(grants: Any) -> list[Permission]:
    """The permissions a grants object says are missing (a check that fails counts as missing: fail closed)."""
    out = []
    for p in PERMISSIONS:
        try:
            ok = bool(getattr(grants, p.check)())
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            out.append(p)
    return out


class Grants:
    """The real permissions, by their preflight calls only (none of them shows a prompt)."""

    def accessibility(self) -> bool:
        return bool(imported("ApplicationServices").AXIsProcessTrusted())

    def screen_recording(self) -> bool:
        return _preflight("CGPreflightScreenCaptureAccess")

    def input_monitoring(self) -> bool:
        return _preflight("CGPreflightListenEventAccess")


def _preflight(name: str) -> bool:
    """A Quartz preflight call; a check that is not there is no grant (C12 #11: fail closed, never assumed)."""
    fn = getattr(imported("Quartz"), name, None)
    return bool(fn()) if callable(fn) else False


class SecureInput:
    """Whether Secure Event Input is on (Carbon's IsSecureEventInputEnabled: a read, never a change). While it is,
    macOS keeps the keyboard from every event tap: Escape twice could go unheard, so Scout does not act. None: it
    cannot be read (fail closed: as on)."""

    def __init__(self) -> None:
        self._fn: Any = None

    def on(self) -> bool | None:
        try:
            if self._fn is None:
                lib = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
                self._fn = lib.IsSecureEventInputEnabled
                self._fn.restype = ctypes.c_bool
            return bool(self._fn())
        except (OSError, AttributeError):
            return None


# ------------------------------------------------------------------------------------------------ processes
PROC_PIDTBSDINFO = 3
BSDINFO_SIZE = 136              # struct proc_bsdinfo (libproc.h)
BSDINFO_PPID = 16               # uint32 pbi_ppid
BSDINFO_START = 120             # uint64 pbi_start_tvsec, then uint64 pbi_start_tvusec


class LibprocProbe:
    """A process's start time and parent from libproc's `proc_pidinfo(PROC_PIDTBSDINFO)`: a reused pid has another
    start time (to the microsecond)."""

    def __init__(self, call: Callable[[int], bytes | None] | None = None):
        self.call = call or self._bsdinfo
        self._lib: Any = None

    def _bsdinfo(self, pid: int) -> bytes | None:
        if self._lib is None:
            self._lib = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib", use_errno=True)
        buf = ctypes.create_string_buffer(BSDINFO_SIZE)
        n = self._lib.proc_pidinfo(ctypes.c_int(int(pid)), ctypes.c_int(PROC_PIDTBSDINFO), ctypes.c_uint64(0), buf,
                                   ctypes.c_int(BSDINFO_SIZE))
        return buf.raw if n == BSDINFO_SIZE else None

    def _info(self, pid: int) -> bytes | None:
        try:
            got = self.call(int(pid))
        except (OSError, ValueError, AttributeError):
            return None
        return got if got and len(got) >= BSDINFO_SIZE else None

    def start_time(self, pid: int) -> str | None:
        b = self._info(pid)
        if b is None:
            return None
        sec, usec = struct.unpack_from("=QQ", b, BSDINFO_START)
        return f"{sec}.{usec:06d}" if sec else None

    def parent(self, pid: int) -> int | None:
        b = self._info(pid)
        return int(struct.unpack_from("=I", b, BSDINFO_PPID)[0]) if b is not None else None


# ------------------------------------------------------------------------------------------------ windows (pure)
def _num(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def windows_from_info(infos: list[dict], front_pid: int | None,
                      names: Callable[[int], tuple[str, ...]] | None = None
                      ) -> tuple[list[bnd.Window], int | None, dict[int, int]]:
    """`CGWindowListCopyWindowInfo`'s answer (front to back) as the binding's windows (bottom to top, in points),
    the id of the window in front (the front app's topmost window on the normal level, else its topmost one), and
    each window's level. A window with no alpha or not on the screen is not viewable."""
    out: list[bnd.Window] = []
    levels: dict[int, int] = {}
    front = None
    fallback = None
    for d in infos:
        try:
            wid = int(d.get("kCGWindowNumber"))
        except (TypeError, ValueError):
            continue
        raw_pid = d.get("kCGWindowOwnerPID")
        pid = int(raw_pid) if isinstance(raw_pid, (int, float)) and not isinstance(raw_pid, bool) and raw_pid > 0 \
            else None
        b = d.get("kCGWindowBounds") or {}
        rect = (int(round(_num(b.get("X")))), int(round(_num(b.get("Y")))), int(round(_num(b.get("Width")))),
                int(round(_num(b.get("Height")))))
        level = int(_num(d.get("kCGWindowLayer")))
        viewable = bool(d.get("kCGWindowIsOnscreen", True)) and _num(d.get("kCGWindowAlpha"), 1.0) > 0 \
            and rect[2] > 0 and rect[3] > 0
        app = str(d.get("kCGWindowOwnerName") or "")
        aliases = tuple(n for n in (names(pid) if (names and pid) else ()) if n and n != app)
        out.append(bnd.Window(wid, pid, rect, viewable, app, str(d.get("kCGWindowName") or "")[:200], aliases))
        levels[wid] = level
        if pid is not None and pid == front_pid and viewable:
            if front is None and level == 0:
                front = wid
            if fallback is None:
                fallback = wid
    out.reverse()
    return out, front if front is not None else fallback, levels


def menu_bar_window(infos: list[dict]) -> int | None:
    """The system's menu bar window (the front app's menu titles are drawn there)."""
    for d in infos:
        if str(d.get("kCGWindowOwnerName") or "") == "Window Server" and str(d.get("kCGWindowName") or "") == \
                "Menubar":
            try:
                return int(d.get("kCGWindowNumber"))
            except (TypeError, ValueError):
                return None
    return None


def to_rgb(data: bytes, width: int, height: int, row_bytes: int, layout: str = "BGRA") -> bytes:
    """32-bit pixels (`layout`: BGRA, the usual little-endian premultiplied-first; ARGB; RGBA; ABGR) as packed RGB
    rows."""
    order = {"BGRA": (2, 1, 0), "ARGB": (1, 2, 3), "RGBA": (0, 1, 2), "ABGR": (3, 2, 1)}.get(layout)
    if order is None:
        raise Refused(f"a frame with the pixel layout {layout!r} cannot be read", "unsupported")
    if row_bytes < width * 4 or len(data) < row_bytes * (height - 1) + width * 4:
        raise Refused("the frame's pixel buffer is shorter than its size says", "failed")
    out = bytearray(width * height * 3)
    r, g, b = order
    if row_bytes == width * 4:
        src = memoryview(data)[:width * height * 4]
        out[0::3], out[1::3], out[2::3] = src[r::4], src[g::4], src[b::4]
    else:
        for y in range(height):
            row = memoryview(data)[y * row_bytes: y * row_bytes + width * 4]
            a = y * width * 3
            dst = memoryview(out)[a:a + width * 3]
            dst[0::3], dst[1::3], dst[2::3] = row[r::4], row[g::4], row[b::4]
    return bytes(out)


def inward(rect: bnd.Rect, scale: float) -> bnd.Rect | None:
    """A rectangle in points as the device pixels wholly inside it (rounded inward: never a pixel of what is
    beside it)."""
    x, y, w, h = rect
    x0, y0 = math.ceil(x * scale - 1e-9), math.ceil(y * scale - 1e-9)
    x1, y1 = math.floor((x + w) * scale + 1e-9), math.floor((y + h) * scale + 1e-9)
    return (x0, y0, x1 - x0, y1 - y0) if x1 > x0 and y1 > y0 else None


def png(rgb: bytes, width: int, height: int) -> bytes:
    """An RGB PNG, every row with filter None (as desk-helper's)."""
    from .local_x11 import helper
    return helper().png(rgb, width, height)


# ------------------------------------------------------------------------------------------------ keys
# macOS virtual key codes (ANSI layout; Freefall act/keys.py) by the key table's macOS names (keys.PLATFORMS "macos"),
# and whether the character needs Shift there. Typed text goes as Unicode strings, never through this table.
KEY_CODES: dict[str, tuple[int, bool]] = {
    **{ch: (code, False) for ch, code in {
        "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13,
        "e": 14, "r": 15, "y": 16, "t": 17, "o": 31, "u": 32, "i": 34, "p": 35, "l": 37, "j": 38, "k": 40, "n": 45,
        "m": 46, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "9": 25, "7": 26, "8": 28, "0": 29, "=": 24,
        "-": 27, "]": 30, "[": 33, "'": 39, ";": 41, "\\": 42, ",": 43, "/": 44, ".": 47, "`": 50,
        "return": 36, "tab": 48, "space": 49, "delete": 51, "escape": 53, "forwarddelete": 117, "home": 115,
        "end": 119, "pageup": 116, "pagedown": 121, "left": 123, "right": 124, "down": 125, "up": 126,
        "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100, "f9": 101, "f10": 109,
        "f11": 103, "f12": 111, "cmd": 55, "shift": 56, "option": 58, "control": 59,
    }.items()},
    "+": (24, True),
}
ESCAPE_KEYCODE = 53
MODIFIER_FLAGS = {"shift": 0x20000, "control": 0x40000, "option": 0x80000, "cmd": 0x100000}   # kCGEventFlagMask…


@dataclass(frozen=True)
class SystemShortcut:
    """A chord macOS itself takes (never the app in front): it would reach outside the bound app, so the backend
    refuses it before anything is sent. Keys by the key table's names."""
    keys: frozenset[str]
    what: str


def _sys(what: str, *keys: str) -> SystemShortcut:
    return SystemShortcut(frozenset(keys), what)


SYSTEM_SHORTCUTS: tuple[SystemShortcut, ...] = (
    _sys("opens Spotlight (it starts other apps)", "cmd", "space"),
    _sys("opens a Finder search window", "cmd", "alt", "space"),
    _sys("switches to another app", "cmd", "tab"),
    _sys("opens Force Quit Applications", "cmd", "alt", "escape"),
    _sys("locks the screen", "ctrl", "cmd", "q"),
    _sys("logs out", "cmd", "shift", "q"),
    _sys("hides every other app", "cmd", "alt", "h"),
    _sys("shows or hides the Dock", "cmd", "alt", "d"),
    _sys("takes a screenshot (another app saves it)", "cmd", "shift", "3"),
    _sys("takes a screenshot (another app saves it)", "cmd", "shift", "4"),
    _sys("opens the screenshot tool", "cmd", "shift", "5"),
    _sys("opens Mission Control", "ctrl", "up"),
    _sys("shows the app's windows in Mission Control", "ctrl", "down"),
    _sys("moves to another Space", "ctrl", "left"),
    _sys("moves to another Space", "ctrl", "right"),
    _sys("switches the input source (the system's)", "ctrl", "space"),
    _sys("opens the emoji and symbols viewer (the system's)", "cmd", "ctrl", "space"),
    _sys("shows the desktop", "f11"),
    *(_sys("moves the keyboard focus to the menu bar, the Dock, a toolbar or a status menu (the system's "
           "keyboard navigation)", "ctrl", f"f{n}") for n in range(1, 13)),
)
CHORD_KEYS = frozenset({"cmd", "ctrl", "alt"})      # held, they make typed text a shortcut


def system_shortcut(held: frozenset[str] | set[str]) -> SystemShortcut | None:
    """The first of SYSTEM_SHORTCUTS whose keys are all down."""
    down = frozenset(held)
    return next((sc for sc in SYSTEM_SHORTCUTS if sc.keys <= down), None)


def key_code(key: str) -> tuple[str, int, bool]:
    """A key table name → (its macOS name, its key code, whether it needs Shift); Cut when this Mac has none."""
    name = keytable.platform_name(key, "macos")
    if name is None or name not in KEY_CODES:
        raise Cut(f"there is no {key} key on a Mac (ANSI key codes): type the text with type \"…\" instead")
    code, shift = KEY_CODES[name]
    return name, code, shift


# ------------------------------------------------------------------------------------------------ the person's input
# CGEventType numbers (stable since 10.4; Quartz's constants of the same names) and the fields Scout reads.
EV_LEFT_DOWN, EV_LEFT_UP, EV_RIGHT_DOWN, EV_RIGHT_UP, EV_MOVED, EV_LEFT_DRAG, EV_RIGHT_DRAG = 1, 2, 3, 4, 5, 6, 7
EV_KEY_DOWN, EV_KEY_UP, EV_FLAGS, EV_SCROLL = 10, 11, 12, 22
EV_OTHER_DOWN, EV_OTHER_UP, EV_OTHER_DRAG = 25, 26, 27
EV_TAP_DISABLED_TIMEOUT, EV_TAP_DISABLED_USER = 0xFFFFFFFE, 0xFFFFFFFF
FIELD_KEYCODE, FIELD_USER_DATA = 9, 42     # kCGKeyboardEventKeycode, kCGEventSourceUserData
TAP_KINDS = {
    EV_KEY_DOWN: "key_down", EV_KEY_UP: "key_up", EV_FLAGS: "key_down",
    EV_LEFT_DOWN: "button_down", EV_RIGHT_DOWN: "button_down", EV_OTHER_DOWN: "button_down",
    EV_LEFT_UP: "button_up", EV_RIGHT_UP: "button_up", EV_OTHER_UP: "button_up",
    EV_SCROLL: "scroll", EV_MOVED: "move", EV_LEFT_DRAG: "move", EV_RIGHT_DRAG: "move", EV_OTHER_DRAG: "move",
}


def from_quartz(etype: int, keycode: int | None, user_data: int | None, at: float) -> person.InputEvent | None:
    """One event the tap saw as an InputEvent (Freefall interrupt.py): Scout's tag in kCGEventSourceUserData makes it
    Scout's own; a modifier pressed or let go (flags changed) is a key of the person."""
    kind = TAP_KINDS.get(int(etype))
    if kind is None:
        return None
    return person.InputEvent(kind, at, escape=(int(etype) == EV_KEY_DOWN and keycode == ESCAPE_KEYCODE),
                             own=(user_data == SCOUT_TAG))


class TapSource:
    """A listen-only Quartz event tap (`kCGEventTapOptionListenOnly`: it never blocks or changes an event) on the
    session, in its own thread with its own run loop. Needs Input Monitoring: without it the tap is not even tried."""
    name = "quartz-tap"

    def __init__(self, clock: Callable[[], float] = time.monotonic, grants: Any = None):
        self.clock = clock
        self.grants = grants or Grants()
        self._loop: Any = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._ready = threading.Event()
        self.error: str | None = None
        self._lost: str | None = None             # the tap was lost while running (a death, never a quiet end)

    def start(self, push: Callable[[person.InputEvent], Any], died: Callable[[str], Any]) -> None:
        q = imported("Quartz")
        if not granted(self.grants, "input-monitoring"):
            p = next(x for x in PERMISSIONS if x.name == "input-monitoring")
            raise LocalError("Input Monitoring is not granted: the tap would not see your keyboard and mouse",
                             permission_fix(p))
        self._thread = threading.Thread(target=self._run, args=(q, push, died), name="scout-person-tap", daemon=True)
        self._thread.start()
        if not self._ready.wait(3.0):
            self.error = self.error or "the event tap did not start within 3 s"
        if self.error:
            self.stop()
            raise LocalError(self.error, "grant Input Monitoring to the app that runs Scout, then quit and reopen it")

    def _run(self, q: Any, push: Callable[[person.InputEvent], Any], died: Callable[[str], Any]) -> None:
        holder: dict = {}

        def stop_loop() -> None:
            try:
                q.CFRunLoopStop(self._loop)
            except Exception:  # noqa: BLE001
                pass

        def callback(proxy, etype, event, refcon):            # noqa: ANN001 - Quartz's signature
            if etype in (EV_TAP_DISABLED_TIMEOUT, EV_TAP_DISABLED_USER):
                tap = holder.get("tap")
                if tap is not None:
                    q.CGEventTapEnable(tap, True)
                    enabled = getattr(q, "CGEventTapIsEnabled", None)
                    if not callable(enabled) or not enabled(tap):      # still off: the person is not heard (a stop)
                        self._lost = "macOS disabled the event tap and it could not be enabled again"
                        stop_loop()
                return event
            try:
                keycode = int(q.CGEventGetIntegerValueField(event, FIELD_KEYCODE)) if etype == EV_KEY_DOWN else None
                tag = int(q.CGEventGetIntegerValueField(event, FIELD_USER_DATA))
                got = from_quartz(int(etype), keycode, tag, self.clock())
                if got is not None:
                    push(got)
            except Exception:  # noqa: BLE001 - a callback never raises into Quartz
                pass
            return event

        mask = 0
        for t in TAP_KINDS:
            mask |= 1 << t
        try:
            tap = q.CGEventTapCreate(q.kCGSessionEventTap, q.kCGHeadInsertEventTap, q.kCGEventTapOptionListenOnly,
                                     mask, callback, None)
        except Exception as e:  # noqa: BLE001
            tap, self.error = None, f"the event tap could not be made ({type(e).__name__}: {e})"
        if tap is None:
            self.error = self.error or "the event tap could not be made (Input Monitoring is off for this app?)"
            self._ready.set()
            return
        holder["tap"] = tap
        source = q.CFMachPortCreateRunLoopSource(None, tap, 0)
        self._loop = q.CFRunLoopGetCurrent()
        q.CFRunLoopAddSource(self._loop, source, q.kCFRunLoopCommonModes)
        q.CGEventTapEnable(tap, True)
        problem = tap_problem(q, KEYBOARD_MASK)
        if problem:
            self.error = problem
            self._ready.set()
            return
        self._ready.set()
        why = "the event tap's run loop ended"
        try:
            q.CFRunLoopRun()
        except Exception as e:  # noqa: BLE001
            why = f"{type(e).__name__}: {e}"
        if self._lost:
            why = self._lost
        if not self._stopping.is_set() or self._lost:
            died(why)

    def stop(self) -> None:
        self._stopping.set()
        if self._loop is not None:
            try:
                imported("Quartz").CFRunLoopStop(self._loop)
            except Exception:  # noqa: BLE001
                pass
            self._loop = None
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(1.0)


KEYBOARD_MASK = (1 << EV_KEY_DOWN) | (1 << EV_FLAGS)     # what the tap must hear for Escape and the person's keys


def tap_problem(q: Any, need: int) -> str | None:
    """Whether this process's listen-only tap really hears the keyboard (C12 #8): Quartz may clear event bits when
    the tap is made, so its mask is read back from the system's tap list. None: it does; else why not (fail closed:
    a list that cannot be read is a problem)."""
    lister = getattr(q, "CGGetEventTapList", None)
    if not callable(lister):
        return "macOS cannot list its event taps (CGGetEventTapList), so whether the tap hears the keyboard is unknown"
    try:
        err, taps, count = lister(64, None, None)
    except Exception as e:  # noqa: BLE001
        return f"the event taps could not be listed ({type(e).__name__})"
    if err:
        return f"the event taps could not be listed (error {err})"
    mine = [t for t in list(taps or ())[:int(count or 0)]
            if int(getattr(t, "tappingProcess", -1)) == os.getpid()
            and int(getattr(t, "options", -1)) == int(q.kCGEventTapOptionListenOnly)]
    if not any(int(getattr(t, "eventsOfInterest", 0)) & need == need and getattr(t, "enabled", False) for t in mine):
        return ("the event tap does not hear the keyboard (macOS cleared its key events, or it is disabled): "
                "Escape twice could go unheard")
    return None


def granted(grants: Any, name: str) -> bool:
    """Whether the named permission is granted (a check that fails: not granted)."""
    return all(p.name != name for p in missing_permissions(grants))


# ------------------------------------------------------------------------------------------------ OS: windows, frames
@dataclass(frozen=True)
class Capture:
    """One way to grab the bound app's windows: `grab(windows, ids, pid, display)` → (bytes, width, height, row bytes,
    layout); `available()` says whether this Mac has it."""
    name: str
    meaning: str
    available: Callable[[], bool]
    grab: Callable[..., tuple[bytes, int, int, int, str]]


def _cgimage(q: Any, image: Any) -> tuple[bytes, int, int, int, str]:
    if image is None:
        raise Refused("the capture returned no image (Screen Recording off for this app?)", "unsupported")
    w, h = int(q.CGImageGetWidth(image)), int(q.CGImageGetHeight(image))
    if int(q.CGImageGetBitsPerPixel(image)) != 32:
        raise Refused("the capture is not 32 bits a pixel", "unsupported")
    info = int(q.CGImageGetBitmapInfo(image))
    little = (info & q.kCGBitmapByteOrderMask) == q.kCGBitmapByteOrder32Little
    alpha = info & q.kCGBitmapAlphaInfoMask
    first = alpha in (q.kCGImageAlphaPremultipliedFirst, q.kCGImageAlphaFirst, q.kCGImageAlphaNoneSkipFirst)
    layout = ("BGRA" if first else "ABGR") if little else ("ARGB" if first else "RGBA")
    data = bytes(q.CGDataProviderCopyData(q.CGImageGetDataProvider(image)))
    return data, w, h, int(q.CGImageGetBytesPerRow(image)), layout


def _quartz_grab(screen: "QuartzWindows", ids: list[int], pid: int) -> tuple[bytes, int, int, int, str]:
    q = screen.q
    bounds = q.CGDisplayBounds(q.CGMainDisplayID())
    image = q.CGWindowListCreateImageFromArray(bounds, ids, q.kCGWindowImageBoundsIgnoreFraming)
    return _cgimage(q, image)


def _wait(fn: Callable[[Callable], Any], seconds: float = CAPTURE_SECONDS) -> tuple:
    done, box = threading.Event(), {}

    def handler(*args):                                        # noqa: ANN002
        box["args"] = args
        done.set()
    fn(handler)
    if not done.wait(seconds):
        raise Refused(f"ScreenCaptureKit did not answer within {seconds:g} s", "timeout")
    return box["args"]


def _sck_grab(screen: "QuartzWindows", ids: list[int], pid: int) -> tuple[bytes, int, int, int, str]:
    sck, q = imported("ScreenCaptureKit"), screen.q
    content, error = _wait(lambda h: sck.SCShareableContent
                           .getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
                               True, True, h))
    if content is None:
        raise Refused(f"no shareable content (Screen Recording off for this app?): {error}", "unsupported")
    main = int(q.CGMainDisplayID())
    display = next((d for d in content.displays() if int(d.displayID()) == main), None)
    if display is None:
        raise Refused("the main display is not shareable", "unsupported")
    want = set(ids)
    windows = [w for w in content.windows() if int(w.windowID()) in want]
    flt = sck.SCContentFilter.alloc().initWithDisplay_includingWindows_(display, windows)
    cfg = sck.SCStreamConfiguration.alloc().init()
    pw, ph = screen.pixel_size()
    cfg.setWidth_(pw)
    cfg.setHeight_(ph)
    cfg.setShowsCursor_(False)
    image, error = _wait(lambda h: sck.SCScreenshotManager
                         .captureImageWithFilter_configuration_completionHandler_(flt, cfg, h))
    if image is None:
        raise Refused(f"ScreenCaptureKit could not capture: {error}", "failed")
    return _cgimage(q, image)


def _has(module: str, attr: str) -> Callable[[], bool]:
    def check() -> bool:
        try:
            return hasattr(importlib.import_module(module), attr)
        except ImportError:
            return False
    return check


CAPTURES: tuple[Capture, ...] = (
    Capture("screencapturekit", "SCScreenshotManager with a filter that holds only the bound app's windows "
                                "(macOS 14 and later)", _has("ScreenCaptureKit", "SCScreenshotManager"), _sck_grab),
    Capture("quartz-windows", "CGWindowListCreateImageFromArray of the bound app's windows only",
            _has("Quartz", "CGWindowListCreateImageFromArray"), _quartz_grab),
)


class QuartzWindows:
    """The windows by owner (CGWindowListCopyWindowInfo), the app in front (NSWorkspace), the main display, frames of
    given windows only (`CAPTURES`), and the pointer. Fakes in tests stand in for it with the same methods."""

    def __init__(self, q: Any, appkit: Any):
        self.q, self.appkit = q, appkit
        self._names: dict[int, tuple[str, ...]] = {}
        self.capture_used: str | None = None
        self.levels: dict[int, int] = {}
        self.menu_bar: int | None = None

    @classmethod
    def open(cls) -> "QuartzWindows":
        return cls(imported("Quartz"), imported("AppKit"))

    def size(self) -> tuple[float, float]:
        b = self.q.CGDisplayBounds(self.q.CGMainDisplayID())
        return float(b.size.width), float(b.size.height)

    def pixel_size(self) -> tuple[int, int]:
        mode = self.q.CGDisplayCopyDisplayMode(self.q.CGMainDisplayID())
        if mode is not None:
            return int(self.q.CGDisplayModeGetPixelWidth(mode)), int(self.q.CGDisplayModeGetPixelHeight(mode))
        main = self.q.CGMainDisplayID()
        return int(self.q.CGDisplayPixelsWide(main)), int(self.q.CGDisplayPixelsHigh(main))

    def _app_names(self, pid: int) -> tuple[str, ...]:
        if pid not in self._names:
            names: tuple[str, ...] = ()
            try:
                app = self.appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
                if app is not None:
                    bid = str(app.bundleIdentifier() or "")
                    names = tuple(n for n in (str(app.localizedName() or ""), bid, bid.rsplit(".", 1)[-1]) if n)
            except Exception:  # noqa: BLE001
                names = ()
            self._names[pid] = names
        return self._names[pid]

    def front_pid(self) -> int | None:
        try:
            app = self.appkit.NSWorkspace.sharedWorkspace().frontmostApplication()
            return int(app.processIdentifier()) if app is not None else None
        except Exception:  # noqa: BLE001
            return None

    def infos(self) -> list[dict]:
        q = self.q
        got = q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements,
                                           q.kCGNullWindowID) or []
        return [dict(d) for d in got]

    def snapshot(self) -> tuple[list[bnd.Window], int | None]:
        infos = self.infos()
        windows, front, levels = windows_from_info(infos, self.front_pid(), self._app_names)
        self.levels, self.menu_bar = levels, menu_bar_window(infos)
        return windows, front

    def pids_of_bundle(self, bundle: str) -> list[int]:
        try:
            apps = self.appkit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle) or []
            return [int(a.processIdentifier()) for a in apps]
        except Exception:  # noqa: BLE001
            return []

    def grab(self, ids: list[int], pid: int) -> tuple[bytes, int, int, int, str]:
        errors = []
        for c in CAPTURES:
            if not c.available():
                continue
            try:
                got = c.grab(self, ids, pid)
                self.capture_used = c.name
                return got
            except Refused as e:
                errors.append(f"{c.name}: {e}")
        raise Refused("no capture worked: " + ("; ".join(errors) or "neither ScreenCaptureKit nor Quartz's window "
                                                                    "capture is there"), "unsupported")

    def pointer(self) -> tuple[float, float]:
        p = self.q.CGEventGetLocation(self.q.CGEventCreate(None))
        return float(p.x), float(p.y)


# ------------------------------------------------------------------------------------------------ OS: accessibility
class MacAX:
    """The Accessibility API (ApplicationServices) for one app at a time; every call fails soft (None, False)."""

    def __init__(self, a: Any):
        self.a = a

    @classmethod
    def open(cls) -> "MacAX":
        return cls(imported("ApplicationServices"))

    def app(self, pid: int) -> Any:
        el = self.a.AXUIElementCreateApplication(int(pid))
        try:
            self.a.AXUIElementSetMessagingTimeout(el, AX_CALL_SECONDS)
        except Exception:  # noqa: BLE001
            pass
        return el

    def attr(self, el: Any, name: str) -> Any:
        try:
            err, value = self.a.AXUIElementCopyAttributeValue(el, name, None)
        except Exception:  # noqa: BLE001
            return None
        return value if err == 0 else None

    def rect(self, el: Any) -> tuple[float, float, float, float] | None:
        pos, size = self.attr(el, "AXPosition"), self.attr(el, "AXSize")
        if pos is None or size is None:
            return None
        try:
            ok1, p = self.a.AXValueGetValue(pos, self.a.kAXValueCGPointType, None)
            ok2, s = self.a.AXValueGetValue(size, self.a.kAXValueCGSizeType, None)
        except Exception:  # noqa: BLE001
            return None
        if not (ok1 and ok2):
            return None
        return float(p.x), float(p.y), float(s.width), float(s.height)

    def children(self, el: Any) -> list:
        return list(self.attr(el, "AXChildren") or [])

    def actions(self, el: Any) -> list[str]:
        try:
            err, names = self.a.AXUIElementCopyActionNames(el, None)
        except Exception:  # noqa: BLE001
            return []
        return [str(n) for n in names or ()] if err == 0 else []

    def perform(self, el: Any, action: str) -> bool:
        """True: done; False: refused before it ran (an error code that says so). A lost answer (the messaging
        timeout's kAXErrorCannotComplete, or the call itself failing) raises Unsure: it may have happened."""
        try:
            err = self.a.AXUIElementPerformAction(el, action)
        except Exception as e:  # noqa: BLE001
            raise Unsure(f"{action}: {type(e).__name__}") from None
        if err == AX_CANNOT_COMPLETE:
            raise Unsure(f"{action}: no answer within {AX_CALL_SECONDS:g} s")
        return err == 0

    def settable(self, el: Any, name: str) -> bool:
        try:
            err, ok = self.a.AXUIElementIsAttributeSettable(el, name, None)
        except Exception:  # noqa: BLE001
            return False
        return err == 0 and bool(ok)

    def set(self, el: Any, name: str, value: Any) -> bool:
        """As `perform`: a lost answer raises Unsure."""
        try:
            err = self.a.AXUIElementSetAttributeValue(el, name, value)
        except Exception as e:  # noqa: BLE001
            raise Unsure(f"setting {name}: {type(e).__name__}") from None
        if err == AX_CANNOT_COMPLETE:
            raise Unsure(f"setting {name}: no answer within {AX_CALL_SECONDS:g} s")
        return err == 0

    def pid(self, el: Any) -> int | None:
        """The process an element belongs to (AXUIElementGetPid), or None."""
        try:
            err, pid = self.a.AXUIElementGetPid(el, None)
        except Exception:  # noqa: BLE001
            return None
        return int(pid) if err == 0 else None


# AX roles (and subroles) as the role names Scout's gate reads (scout/computer/gate.py ROLE_KINDS) and desk-helper's
# table order (CONTROL_ROLES, CONTENT_ROLES, CONTAINER_ROLES). A subrole entry decides before its role's. An AX role
# not here keeps its own name without "AX", lower case: the gate reads it as unknown (focused: fail closed).
MAC_ROLES: dict[str, str] = {
    "AXSecureTextField": "password text", "AXSearchField": "search field", "AXTabButton": "page tab",
    "AXSwitch": "switch", "AXToggle": "toggle button", "AXDialog": "dialog", "AXSystemDialog": "dialog",
    "AXFloatingWindow": "window", "AXStandardWindow": "window",
    "AXButton": "push button", "AXCheckBox": "check box", "AXRadioButton": "radio button",
    "AXTextField": "entry", "AXTextArea": "entry multi line", "AXComboBox": "combo box",
    "AXPopUpButton": "push button menu", "AXMenuButton": "push button menu", "AXLink": "link",
    "AXMenuItem": "menu item", "AXMenuBarItem": "menu item", "AXSlider": "slider", "AXIncrementor": "spin button",
    "AXDisclosureTriangle": "toggle button", "AXCell": "table cell", "AXRow": "list item",
    "AXStaticText": "label", "AXHeading": "heading", "AXImage": "image", "AXWebArea": "document web",
    "AXWindow": "window", "AXSheet": "dialog", "AXGroup": "group", "AXToolbar": "tool bar", "AXMenuBar": "menu bar",
    "AXMenu": "panel", "AXTabGroup": "panel", "AXSplitGroup": "panel", "AXScrollArea": "panel",
    "AXScrollBar": "scroll bar", "AXApplication": "application", "AXColorWell": "push button",
    "AXLevelIndicator": "slider", "AXList": "panel", "AXTable": "panel", "AXOutline": "panel",
}
TEXT_ROLES = frozenset({"entry", "entry multi line", "search field", "combo box", "terminal"})
VALUE_IS_NAME = frozenset({"AXStaticText", "AXHeading"})     # their AXValue is the text they show
LABEL_ROLES = frozenset({"AXStaticText"})                     # what a field's AXTitleUIElement may be read as
# Apps whose text area is a terminal (Return runs a command): C3's terminal rules apply to it there.
TERMINAL_APPS = ("terminal", "iterm", "iterm2", "com.apple.terminal", "com.googlecode.iterm2", "warp", "wezterm",
                 "ghostty", "alacritty", "kitty", "hyper")
NODE_ATTRS = ("AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXEnabled", "AXFocused", "AXPlaceholderValue")


def scout_role(role: str, subrole: str = "", terminal: bool = False) -> str:
    if subrole in MAC_ROLES and not (subrole == "AXSecureTextField" and role not in ("AXTextField",
                                                                                     "AXSecureTextField")):
        return MAC_ROLES[subrole]
    got = MAC_ROLES.get(role) or (role[2:] if role.startswith("AX") else role).lower()
    if terminal and role == "AXTextArea":
        return "terminal"
    return got


def is_secure(role: str, subrole: str) -> bool:
    return role == "AXSecureTextField" or subrole == "AXSecureTextField"


def group_of(role: str, enabled: bool, name: str) -> int | None:
    from .local_x11 import helper
    return helper().group_of(role, enabled, name)


# ------------------------------------------------------------------------------------------------ OS: real input
class QuartzInput:
    """Quartz events (`CGEventPost` at the HID tap), every one tagged with SCOUT_TAG; only made with
    SCOUT_COMPUTER_DRIVE=yes. Fakes in tests stand in for it with the same methods."""
    DOUBLE_SECONDS = 0.5

    def __init__(self, q: Any):
        self.q = q
        self.source = q.CGEventSourceCreate(q.kCGEventSourceStateHIDSystemState)
        try:
            q.CGEventSourceSetLocalEventsSuppressionInterval(self.source, 0.0)
        except Exception:  # noqa: BLE001
            pass
        self._last_up: tuple[str, float, float, float, int] | None = None   # button, x, y, when, clicks

    @classmethod
    def open(cls) -> "QuartzInput":
        return cls(imported("Quartz"))

    def _post(self, e: Any, flags: int, pid: int | None = None) -> None:
        """Tagged; a keyboard event goes to one process only (`pid`, CGEventPostToPid: never through macOS's own
        shortcut handling, never to another app); without that call keys are refused (fail closed)."""
        q = self.q
        q.CGEventSetFlags(e, flags)
        q.CGEventSetIntegerValueField(e, FIELD_USER_DATA, SCOUT_TAG)
        if pid is None:
            q.CGEventPost(q.kCGHIDEventTap, e)
            return
        to_pid = getattr(q, "CGEventPostToPid", None)
        if not callable(to_pid):
            raise Cut("this macOS cannot send keys to one app only (no CGEventPostToPid): keys are refused")
        to_pid(int(pid), e)

    def _types(self, button: str) -> tuple[int, int, int, int]:
        q = self.q
        return {"left": (EV_LEFT_DOWN, EV_LEFT_UP, EV_LEFT_DRAG, q.kCGMouseButtonLeft),
                "right": (EV_RIGHT_DOWN, EV_RIGHT_UP, EV_RIGHT_DRAG, q.kCGMouseButtonRight),
                "middle": (EV_OTHER_DOWN, EV_OTHER_UP, EV_OTHER_DRAG, q.kCGMouseButtonCenter)}[button]

    def move(self, x: float, y: float, held: tuple[str, ...], flags: int) -> None:
        if held:
            _, _, drag, btn = self._types(held[0])
            e = self.q.CGEventCreateMouseEvent(self.source, drag, (x, y), btn)
        else:
            e = self.q.CGEventCreateMouseEvent(self.source, EV_MOVED, (x, y), self.q.kCGMouseButtonLeft)
        self._post(e, flags)

    def button(self, button: str, down: bool, x: float, y: float, flags: int) -> None:
        """A press or release; a press at the same place soon after the last click counts on (a double click is a
        click state of 2), and its release carries the same count."""
        dn, up, _, btn = self._types(button)
        now = time.monotonic()
        if down:
            last = self._last_up
            again = bool(last and last[0] == button and abs(last[1] - x) < 4 and abs(last[2] - y) < 4
                         and now - last[3] <= self.DOUBLE_SECONDS)
            self._down_clicks = last[4] + 1 if again else 1
        clicks = max(1, getattr(self, "_down_clicks", 1))
        e = self.q.CGEventCreateMouseEvent(self.source, dn if down else up, (x, y), btn)
        self.q.CGEventSetIntegerValueField(e, self.q.kCGMouseEventClickState, clicks)
        self._post(e, flags)
        if not down:
            self._last_up = (button, x, y, now, clicks)

    def key(self, code: int, down: bool, flags: int, pid: int | None = None) -> None:
        self._post(self.q.CGEventCreateKeyboardEvent(self.source, code, down), flags, pid)

    def text(self, ch: str, flags: int, pid: int | None = None) -> None:
        for down in (True, False):
            e = self.q.CGEventCreateKeyboardEvent(self.source, 0, down)
            self.q.CGEventKeyboardSetUnicodeString(e, len(ch.encode("utf-16-le")) // 2, ch)
            self._post(e, flags, pid)

    def scroll(self, dx: int, dy: int, flags: int, at: tuple[float, float] | None = None) -> None:
        e = self.q.CGEventCreateScrollWheelEvent(self.source, self.q.kCGScrollEventUnitLine, 2, int(dy), int(dx))
        if at is not None:
            self.q.CGEventSetLocation(e, (float(at[0]), float(at[1])))
        self._post(e, flags)

    def pointer(self) -> tuple[float, float]:
        p = self.q.CGEventGetLocation(self.q.CGEventCreate(None))
        return float(p.x), float(p.y)


# ------------------------------------------------------------------------------------------------ the backend
@dataclass
class _Listed:
    id: int
    el: Any
    entry: dict


class LocalMacBackend(LocalBackend):
    """A person's own Mac, bound to one app. The OS layer (`screen`: windows and frames, `ax`: accessibility,
    `input`: Quartz events, only with SCOUT_COMPUTER_DRIVE=yes, `source`: the person's input, `probe`: processes,
    `grants`: the permissions) is made at `connect` unless given (tests give fakes)."""
    name = "local-mac"
    platform = "macos"
    disposable = False                    # a person's own desktop, never: C3's terminal rules ask the person

    def __init__(self, *, screen: Any = None, ax: Any = None, input: Any = None, grants: Any = None,
                 secure: Any = None, **kw: Any):
        super().__init__(**kw)
        self.screen, self.ax, self.input, self.grants = screen, ax, input, grants
        self.secure = secure                  # Secure Event Input (`SecureInput`); made at connect unless given
        self.listed: dict[int, _Listed] = {}
        self.scale = 1.0
        self._terminal = False                # the bound app is a terminal: its text area is one (C3's rules)
        self._windows: list[bnd.Window] = []

    # -- connecting
    def _connect(self) -> None:
        if self.screen is None:                   # a given (fake) screen means no real session is needed
            problem = session_problem(self.os_platform)
            if problem is not None:
                raise problem
            for lib in LIBRARIES:
                if lib.required:
                    imported(lib.module)
        self.grants = self.grants or Grants()
        missing = missing_permissions(self.grants)
        if missing:                               # fail closed: never a prompt, never half the desktop
            raise LocalError("macOS has not granted " + ", ".join(p.pane.split(" (")[0] for p in missing)
                             + " to the app that runs Scout; without all three Scout does not use your Mac",
                             " ".join(f"{p.name}: {permission_fix(p, self.environ)}." for p in missing))
        self._drive_setting()
        self.secure = self.secure or SecureInput()
        self.probe = self.probe or LibprocProbe()
        self.screen = self.screen or QuartzWindows.open()
        self.ax = self.ax or MacAX.open()
        if self.own_pids is None:
            self.own_pids = self._host_pids()
        windows, front = self.screen.snapshot()
        self._bind(windows, front)
        self._start_monitor(lambda: TapSource(clock=self.clock, grants=self.grants))
        if self.drive and self.input is None:
            self.input = QuartzInput.open()
        self._terminal = any(bnd.app_key(n) in {bnd.app_key(t) for t in TERMINAL_APPS}
                             for n in (self.binding.app, *self._aliases()))

    def _host_pids(self) -> frozenset[int]:
        """Scout's ancestors, the terminals showing its tmux session, and the app Scout runs in even when it is no
        parent (iTerm, an IDE's terminal behind a detached server): by __CFBundleIdentifier, and by the bundles its
        TERM_PROGRAM names (`HOST_BUNDLES`). A terminal that names itself but whose app cannot be found is refused
        (C12 #12: Scout could bind to its own host app)."""
        own = set(host_pids(self.probe, self.environ, self.run))
        env = os.environ if self.environ is None else self.environ
        lookup = getattr(self.screen, "pids_of_bundle", None)
        bundles = [b for b in (host_bundle(env), *HOST_BUNDLES.get(str(env.get("TERM_PROGRAM", "")), ())) if b]
        found = {p for b in bundles for p in (lookup(b) if callable(lookup) else [])}
        term = str(env.get("TERM_PROGRAM", ""))
        if term and term != "tmux" and not found:
            raise LocalError(f"Scout runs in a terminal ({host_app(env)}) whose app cannot be found among the running "
                             "apps: Scout could bind to the app it runs in",
                             "run Scout from Terminal or iTerm directly (not from a detached server), or start it with "
                             "__CFBundleIdentifier set to the bundle id of the app it runs in")
        return frozenset(own | found)

    def _aliases(self) -> tuple[str, ...]:
        try:
            windows, _ = self.screen.snapshot()
        except Exception:  # noqa: BLE001
            return ()
        pid = self.binding.process.pid if self.binding else None
        return tuple(a for w in windows if w.pid == pid for a in w.aliases)

    def _interrupted(self) -> str | None:
        why = super()._interrupted()
        if why:
            return why
        on = self.secure.on() if self.secure is not None else None
        if on is not False:
            return ("Secure Event Input is on (a password field, or an app that keeps it on, such as a terminal's "
                    "Secure Keyboard Entry), or it cannot be read: macOS then hides the keyboard from Scout's monitor, "
                    "so Escape twice could go unheard and Scout does not act; the person turns it off, then look again")
        return None

    def _describe_more(self) -> str:
        return (" On this Mac the shortcut key is cmd (⌘); the app's menu bar is listed while it is in front "
                "(never the Apple menu); only the main display is used.")

    # -- the binding (in points)
    def _snapshot(self) -> tuple[list[bnd.Window], int | None]:
        windows, front = self.screen.snapshot()
        self._windows = list(windows)
        return windows, front

    def _screen_rect(self) -> bnd.Rect:
        w, h = self.screen.size()
        return (0, 0, int(w), int(h))

    def _more_view(self, v: bnd.View) -> bnd.View:
        """While the app is in front, its menu bar's titles (from its own AXMenuBar; never the Apple menu) are shown
        and may be acted on, minus any other app's window above the menu bar."""
        if v.state != bnd.BOUND or self.ax is None:
            return v
        rects = [r for r, _ in self._menu_items()]
        if not rects:
            return v
        # What covers the menu bar, by the real stacking order (C12 #4): every other app's window stacked above the
        # system's menu bar window, or on a higher level. No menu bar window known: no menu (fail closed).
        windows = self._last_windows()
        menu = getattr(self.screen, "menu_bar", None)
        at = next((i for i, w in enumerate(windows) if w.id == menu), None)
        if at is None:
            return v
        covers = [w.rect for i, w in enumerate(windows) if w.viewable and w.id != menu
                  and w.pid != self.binding.process.pid and (i > at or self._level(w.id) > MENU_BAR_LEVEL)]
        for c in covers:
            rects = bnd.subtract_all(rects, c)
        return replace(v, keep=v.keep + tuple(rects))

    def _last_windows(self) -> list[bnd.Window]:
        return self._windows

    def _level(self, wid: int) -> int:
        return int((getattr(self.screen, "levels", None) or {}).get(wid, 0))

    def _menu_items(self) -> list[tuple[bnd.Rect, Any]]:
        """The bound app's menu bar items (points), never the Apple menu (`app_menu_items`)."""
        app = self.ax.app(self.binding.process.pid)
        bar = self.ax.attr(app, "AXMenuBar")
        out = []
        for item in self._app_menu_items(self.ax.children(bar) if bar is not None else []):
            r = self.ax.rect(item)
            if r is not None and r[2] > 0 and r[3] > 0:
                out.append(((int(r[0]), int(r[1]), int(math.ceil(r[2])), int(math.ceil(r[3]))), item))
        return out

    def _app_menu_items(self, items: list) -> list:
        """A menu bar's items without the Apple menu (Shut Down, Log Out: the system's). C12 #4: never told by the
        order of the children alone: the item titled Apple, the first child and the leftmost item are all left out
        (whichever the Apple menu is, it is one of them; an app menu left out is only a menu Scout cannot use)."""
        def left(item: Any) -> float:
            r = self.ax.rect(item)
            return r[0] if r is not None else -math.inf
        out = [it for it in items[1:] if str(self.ax.attr(it, "AXTitle") or "").strip().casefold() != "apple"
               and str(self.ax.attr(it, "AXIdentifier") or "") != "com.apple.menu.apple"]
        if out and items:
            leftmost = min(items, key=left)
            out = [it for it in out if it is not leftmost]
        return out

    # -- frames (device pixels)
    def _capture(self, timeout: float) -> Frame:
        with self._guard():
            before = self.view()
            pw, ph = self.screen.pixel_size()
            w_pt, h_pt = self.screen.size()
            ids = [w.id for w in before.windows if w.viewable] if before.state in (bnd.BOUND, bnd.NOT_FRONT) else []
            menu = getattr(self.screen, "menu_bar", None)
            if ids and before.state == bnd.BOUND and menu is not None:
                ids.append(menu)
            if ids:
                data, w, h, row, layout = self.screen.grab(ids, self.binding.process.pid)
                if (w, h) != (pw, ph):                # one transform for the frame, the table and every target
                    raise Refused(f"the capture is {w}x{h} but the display is {pw}x{ph} pixels: the frame and the "
                                  "element table would disagree; look again", "failed")
                after = self.view()
                keep = after.keep if before.same(after) else ()      # the windows moved during the grab: nothing
                rgb = to_rgb(data, w, h, row, layout)
            else:                                   # gone, or no window: a black frame, nothing grabbed at all
                w, h, keep = pw, ph, ()
                rgb = bytes(w * h * 3)
        self.scale = pw / w_pt if w_pt else 1.0          # the display's own scale: `_scale_now`'s
        keep_px = [r for r in (inward(k, self.scale) for k in keep) if r is not None]
        rgb = bnd.mask_rgb(rgb, w, h, keep_px)
        return Frame(png(rgb, w, h), w, h, region=(0.0, 0.0, float(w_pt), float(h_pt)), scale=self.scale)

    def _to_points(self, rect: tuple) -> tuple[float, float, float, float]:
        s = self.scale or 1.0
        x, y, w, h = rect
        return x / s, y / s, w / s, h / s

    def _px(self, r: tuple[float, float, float, float]) -> list[int]:
        s = self.scale
        return [int(round(r[0] * s)), int(round(r[1] * s)), int(round(r[2] * s)), int(round(r[3] * s))]

    # -- the element table
    def _scale_now(self) -> None:
        try:
            w_pt, _ = self.screen.size()
            pw, _ = self.screen.pixel_size()
            if w_pt:
                self.scale = pw / w_pt
        except Exception:  # noqa: BLE001
            pass

    def _read(self, el: Any) -> dict | None:
        """One node: role, name, value (never a password field's), enabled, focused, rectangle (points)."""
        ax = self.ax
        role = str(ax.attr(el, "AXRole") or "")
        if not role:
            return None
        subrole = str(ax.attr(el, "AXSubrole") or "")
        secure = is_secure(role, subrole)
        srole = scout_role(role, subrole, self._terminal)
        name = str(ax.attr(el, "AXTitle") or ax.attr(el, "AXDescription") or "")
        value = None
        if not secure and role in VALUE_IS_NAME and not name:
            name = str(ax.attr(el, "AXValue") or "")
        if not name.strip() and srole in TEXT_ROLES | {"password text"}:
            label = ax.attr(el, "AXTitleUIElement")
            if label is not None and self._is_label(label):
                name = str(ax.attr(label, "AXValue") or ax.attr(label, "AXTitle") or "")
            if not name.strip():
                name = str(ax.attr(el, "AXPlaceholderValue") or "")
        if not secure and srole in TEXT_ROLES:
            raw = ax.attr(el, "AXValue")
            value = str(raw)[:MAX_TEXT] if isinstance(raw, str) else None
        enabled = ax.attr(el, "AXEnabled")
        return {"role": srole, "name": " ".join(name.split())[:MAX_NAME], "value": value,
                "enabled": True if enabled is None else bool(enabled), "focused": bool(ax.attr(el, "AXFocused")),
                "password": secure, "rect": ax.rect(el), "_ax": role}

    def _is_label(self, el: Any) -> bool:
        """A field's label is read only when it is a static text of the bound app (C12 #6: a label reference that
        points at a secure field, or at another app's element, is never read)."""
        role, subrole = str(self.ax.attr(el, "AXRole") or ""), str(self.ax.attr(el, "AXSubrole") or "")
        pid_of = getattr(self.ax, "pid", None)
        return (role in LABEL_ROLES and not is_secure(role, subrole) and callable(pid_of)
                and pid_of(el) == self.binding.process.pid)

    def _walk(self) -> tuple[list[tuple[Any, dict]], str | None]:
        ax = self.ax
        app = ax.app(self.binding.process.pid)
        found: list[tuple[Any, dict]] = []
        state = {"nodes": 0, "partial": None}
        deadline = self.clock() + WALK_SECONDS

        def stop(why: str) -> bool:
            state["partial"] = state["partial"] or why
            return False

        def go(el: Any, depth: int) -> bool:
            if self.clock() > deadline:
                return stop(f"the walk took longer than {WALK_SECONDS:g} s")
            if state["nodes"] >= MAX_NODES:
                return stop(f"more than {MAX_NODES} accessibility nodes")
            if depth > MAX_DEPTH:
                stop(f"the tree is deeper than {MAX_DEPTH}")
                return True
            state["nodes"] += 1
            n = self._read(el)
            if n is None:
                return True
            r = n["rect"]
            if r is not None and r[2] > 0 and r[3] > 0:
                group = group_of(n["role"], n["enabled"], n["name"])
                if group is not None:
                    found.append((el, {**n, "_group": group}))
            if n["password"]:
                return True                       # nothing under a password field is walked
            kids = ax.children(el)
            if n["_ax"] == "AXMenuBar":
                kids = self._app_menu_items(kids)  # never the Apple menu
            elif n["_ax"] == "AXMenuBarItem" and not ax.attr(el, "AXSelected"):
                return True                       # a closed menu: its items are not on the screen
            for k in kids:
                if not go(k, depth + 1):
                    return False
            return True

        for top in ax.children(app):
            if not go(top, 1):
                break
        return found, state["partial"]

    def _elements(self, timeout: float) -> list[Element] | Result:
        v = self.view()
        if v.state in (bnd.GONE, bnd.NO_WINDOW):
            self.partial = f"{v.reason}; {v.fix}"
            self.listed = {}
            return []
        self._scale_now()
        with self._guard():
            found, partial = self._walk()
            shown = []
            for el, n in found:
                x, y, w, h = n["rect"]
                if bnd.contains(v.keep, x + w / 2, y + h / 2):    # covered by another window: not shown, not listed
                    shown.append((el, n))
            shown.sort(key=lambda f: (f[1]["_group"], f[1]["rect"][1], f[1]["rect"][0]))
            if len(shown) > MAX_ELEMENTS:
                partial = partial or f"more than {MAX_ELEMENTS} elements on the screen; the first {MAX_ELEMENTS} listed"
                shown = shown[:MAX_ELEMENTS]
            self.listed, table = {}, []
            for i, (el, n) in enumerate(shown, 1):
                entry = {"role": n["role"], "name": n["name"], "value": None if n["password"] else n["value"],
                         "enabled": n["enabled"], "rect": self._px(n["rect"]), "password": n["password"],
                         "focused": n["focused"]}
                self.listed[i] = _Listed(i, el, entry)
                table.append(Element(i, entry["role"], entry["name"], entry["value"], entry["enabled"],
                                     tuple(entry["rect"]), entry["password"], entry["focused"]))
        notes = [partial] + ([f"{v.reason}: acting is refused until it is"] if not v.acting else [])
        self.partial = "; ".join(n for n in notes if n) or None
        return table

    @staticmethod
    def _same(a: dict, b: dict) -> bool:
        return ((a.get("role"), a.get("name"), [int(x) for x in a.get("rect") or ()], bool(a.get("enabled")),
                 bool(a.get("password"))) ==
                (b.get("role"), b.get("name"), [int(x) for x in b.get("rect") or ()], bool(b.get("enabled")),
                 bool(b.get("password"))))

    def _lookup(self, element: Element) -> tuple[Any, dict] | Result:
        want = {"role": element.role, "name": element.name, "rect": list(element.rect), "enabled": element.enabled,
                "password": element.password}
        listed = self.listed.get(element.id)
        if listed is None:                        # no table read on this connection: read it again
            got = self._elements(5.0)
            listed = self.listed.get(element.id) if isinstance(got, list) else None
            if listed is None:
                return Result.fail(GONE, "gone")
            if not self._same(listed.entry, want):
                return Result.fail(CHANGED, "changed")
        self._scale_now()
        now = self._read(listed.el)
        if now is None or now["rect"] is None:
            return Result.fail(GONE, "gone")
        entry = {**{k: v for k, v in now.items() if not k.startswith("_")}, "rect": self._px(now["rect"])}
        if not self._same(entry, want) or not self._same(listed.entry, want):
            return Result.fail(CHANGED, "changed")
        listed.entry = {**listed.entry, **entry}
        return listed.el, listed.entry

    def _press(self, el: Any) -> bool:
        names = self.ax.actions(el)
        action = next((a for a in PRESS_ACTIONS if a in names), None)
        if action is None:
            return False
        self._check_now()                         # the person, the binding: just before the action
        return self.ax.perform(el, action)

    def _focus(self, el: Any) -> bool:
        if not self.ax.settable(el, "AXFocused"):
            return False
        self._check_now()
        return self.ax.set(el, "AXFocused", True)

    def _secure(self, el: Any) -> bool:
        return is_secure(str(self.ax.attr(el, "AXRole") or ""), str(self.ax.attr(el, "AXSubrole") or ""))

    def _insert(self, el: Any, text: str, entry: dict) -> str | None:
        """Text into the element; a secure field (now, or once focused) is a hard refusal: never typed into by any
        way (C12 #7: None would mean "type through Quartz")."""
        if entry.get("password") or self._secure(el):
            raise Refused("typing into a password field is refused", "refused")
        if self.ax.settable(el, "AXSelectedText"):
            if self.ax.settable(el, "AXFocused"):
                self._check_now()
                self.ax.set(el, "AXFocused", True)
                if self._secure(el):              # a field that turns secure when focused
                    raise Refused("typing into a password field is refused", "refused")
            self._check_now()
            if self.ax.set(el, "AXSelectedText", text):
                return "ax-insert"
        if self.ax.settable(el, "AXValue"):
            now = self.ax.attr(el, "AXValue")
            if self._secure(el):
                raise Refused("typing into a password field is refused", "refused")
            self._check_now()
            if self.ax.set(el, "AXValue", (now if isinstance(now, str) else "") + text):
                return "ax-value"
        return None

    # -- where the keyboard goes
    def _system_shortcut(self, held: frozenset[str]) -> str | None:
        sc = system_shortcut(held)
        return f"is macOS's own shortcut: it {sc.what}" if sc is not None else None

    def _keyboard_problem(self, view: bnd.View) -> str | None:
        """Keys go to the frontmost app's focused window: the bound app must be frontmost (NSWorkspace) and its
        focused window (AXFocusedWindow) on what the frame shows of the main display (C12 #9: never a window on a
        second display, which the frame does not show)."""
        reader = getattr(self.screen, "front_pid", None)
        try:
            front = reader() if callable(reader) else None
        except Exception:  # noqa: BLE001
            front = None
        if front != self.binding.process.pid:
            return f"{view.app} is not the frontmost app (keys would go to another app): refused"
        win = self.ax.attr(self.ax.app(self.binding.process.pid), "AXFocusedWindow")
        r = self.ax.rect(win) if win is not None else None
        if r is None:
            return f"{view.app}'s focused window cannot be read, so where keys go is unknown: refused"
        sx, sy, sw, sh = self._screen_rect()
        inside = sx <= r[0] and sy <= r[1] and r[0] + r[2] <= sx + sw and r[1] + r[3] <= sy + sh
        if not inside or not any(bnd.intersect(k, (int(r[0]), int(r[1]), max(1, int(r[2])), max(1, int(r[3]))))
                                 for k in view.keep):
            return (f"{view.app}'s focused window is not on what Scout may see (another display, or covered): keys "
                    "would go there unseen: refused")
        return None

    def _focused_field(self) -> dict | str | None:
        el = self.ax.attr(self.ax.app(self.binding.process.pid), "AXFocusedUIElement")
        if el is None:
            return None
        role = str(self.ax.attr(el, "AXRole") or "")
        r = self.ax.rect(el)
        if not role or r is None:
            return UNKNOWN_FOCUS
        self._scale_now()
        return {"rect": self._px(r), "password": is_secure(role, str(self.ax.attr(el, "AXSubrole") or ""))}

    # -- real events (points)
    def _can_send(self) -> bool:
        return self.input is not None

    def _pieces(self, e: ev.Event) -> list[ev.Event]:
        if isinstance(e, ev.Text):                # one character at a time: a pause cuts typing at once
            return [ev.Text(ch) for ch in e.text]
        if isinstance(e, (ev.KeyDown, ev.KeyUp)):
            key_code(e.key)                       # no such key here: Cut, before anything is sent
            return [e]
        if isinstance(e, (ev.MouseMove, ev.MouseDown, ev.MouseUp, ev.Scroll)):
            return [e]
        raise Cut(f"{type(e).__name__} is not posted on this desktop")

    def _flags(self, e: ev.Event | None = None) -> int:
        held = list(self._keys)
        if isinstance(e, ev.KeyDown) and e.key not in held:
            held.append(e.key)
        if isinstance(e, ev.KeyUp) and e.key in held:
            held.remove(e.key)
        flags = 0
        for k in held:
            name = keytable.platform_name(k, "macos")
            flags |= MODIFIER_FLAGS.get(name or "", 0)
        return flags

    def _send(self, e: ev.Event) -> None:
        inp = self.input
        if inp is None:
            raise Cut("real events are off on your own desktop")
        if isinstance(e, ev.MouseMove):
            inp.move(e.x, e.y, tuple(self._buttons), self._flags())
        elif isinstance(e, ev.MouseDown):           # at the live point `_aim` checked, never a cached one
            x, y = self._aimed if self._aimed is not None else inp.pointer()
            inp.button(e.button, True, x, y, self._flags())
        elif isinstance(e, ev.MouseUp):             # letting go where the pointer is now (no jump)
            x, y = inp.pointer()
            inp.button(e.button, False, x, y, self._flags())
        elif isinstance(e, (ev.KeyDown, ev.KeyUp)):    # keys to the bound app's process only (CGEventPostToPid)
            _, code, shift = key_code(e.key)
            inp.key(code, isinstance(e, ev.KeyDown), self._flags(e) | (MODIFIER_FLAGS["shift"] if shift else 0),
                    pid=self.binding.process.pid)
        elif isinstance(e, ev.Text):
            inp.text(e.text, self._flags(), pid=self.binding.process.pid)
        elif isinstance(e, ev.Scroll):              # the scroll event carries the checked point as its location
            at = self._aimed if self._aimed is not None else inp.pointer()
            inp.scroll(e.dx, e.dy, self._flags(), at=at)

    def _pointer(self) -> tuple[float, float]:
        if self.input is not None:
            return self.input.pointer()
        return self.screen.pointer()


# ------------------------------------------------------------------------------------------------ startup checks
def preflight(environ: dict | None = None, platform: str | None = None, *, grants: Any = None,
              open_source: Callable[[], Any] | None = None, modules: Callable[[str], Any] | None = None) -> list[Check]:
    """`scout doctor`'s checks of your Mac, in order: macOS, the PyObjC extra, each of the three permissions (all
    three reported; never a prompt), the input monitor (only with Input Monitoring granted: the tap listens for a
    moment and stops), SCOUT_COMPUTER_DRIVE. Nothing is bound, captured or posted."""
    problem = session_problem(platform)
    if problem is not None:
        return [Check("macos", False, problem.cause, problem.fix)]
    out = [Check("macos", True, "macOS")]
    load = modules or imported
    for lib in LIBRARIES:
        try:
            load(lib.module)
        except LocalError as e:
            if lib.required:
                return out + [Check("pyobjc", False, e.cause, e.fix)]
            out.append(Check("screencapturekit", True, f"{lib.package} is not installed: Quartz's window capture is "
                                                       "used"))
    out.append(Check("pyobjc", True, "the PyObjC frameworks are installed"))
    g = grants or Grants()
    missing = {p.name for p in missing_permissions(g)}
    for p in PERMISSIONS:
        ok = p.name not in missing
        out.append(Check(p.name, ok, f"{p.pane.split(' (')[0]} is granted to {host_app(environ)}" if ok else
                         f"{p.pane.split(' (')[0]} is missing for {host_app(environ)}: needed for {p.needed_for}",
                         "" if ok else permission_fix(p, environ)))
    if "input-monitoring" not in missing:
        try:
            src = (open_source or (lambda: TapSource(grants=g)))()
            src.start(lambda e: None, lambda why: None)
            src.stop()
            out.append(Check("input-monitor", True, "a listen-only event tap can be made (Scout's own events are "
                                                    "told from yours by their tag)"))
        except LocalError as e:
            out.append(Check("input-monitor", False, e.cause, e.fix))
    try:
        drive = drive_enabled(environ)
        out.append(Check("drive", True, "SCOUT_COMPUTER_DRIVE=yes: real pointer and keyboard events on" if drive else
                                        "elements only (SCOUT_COMPUTER_DRIVE is not yes)"))
    except ValueError as e:
        out.append(Check("drive", False, str(e).split(". Fix:")[0], "set SCOUT_COMPUTER_DRIVE to yes or no in .env"))
    return out
