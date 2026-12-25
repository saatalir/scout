"""V2 C11 — a person's own Linux desktop (X11): `LocalX11Backend`, in this process, on this machine's session.

The person's files, accounts and other apps are there, so this backend adds three things to every gate C3 keeps
(it is never `disposable`: an unchecked or destructive terminal command asks the person):

- **Bound to one app** (scout/computer/binding.py): by pid and process start time, and by window. A frame shows
  only that app's windows (everything else black), the element table lists only its elements (AT-SPI apps of that
  pid, on what the frame shows), every event aimed outside them is refused, and while the app is gone, shows no
  window or is not in front every acting line is refused (fail closed). `open` is refused: it would start another
  app. Only the app's own windows are reported (`windows`): another app's name or title never reaches the model.
- **Elements only by default.** Scout acts through accessibility only (press an element's action, focus it,
  insert text into it). Real pointer and keyboard events (XTest) need `SCOUT_COMPUTER_DRIVE=yes`; without it a line
  that needs them is refused with that fix.
- **The person comes first** (scout/computer/person.py): an input monitor (`XInputSource`, XInput2 raw events,
  listen only) sees the person's keyboard and mouse; their input pauses Scout at once (what Scout holds is let go,
  the turn refused, the model told) until they have been idle for `person.IDLE_SECONDS`; Escape twice stops the run
  through C10's stop. Scout's own events come from the XTest device and are never taken for the person's.

Scout lets go only of what it pressed itself (`_held`, `_release_all`): never a key the person holds.

The X11 and AT-SPI code is desk-helper's (deploy/desktop/desk-helper, C4), imported as a module (`helper()`): the
helper must stay one self-contained file in the desktop image, and moving its classes into a package both import
would change the image's hash (every VM desktop rebuilt) for no change in behaviour. The OS libraries (python3-xlib,
python3-gi with Atspi 2.0) are imported only when this backend connects; when they are missing the error names the
Debian/Ubuntu packages (`LIBRARIES`).

Ported in design from Freefall's Linux client (https://github.com/walidboulanouar/freefall at 67d3757, MIT licence;
see LICENSES/freefall-MIT.txt): `clients/linux/src/windows.rs` (windows by `_NET_WM_PID`, bottom to top, owned only
when the pid's start time matches), `clients/core/src/privacy.rs` (private mode), `clients/linux/src/monitor.rs`
(XInput2 raw events, XTest devices are the agent's own).
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import select
import struct
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import binding as bnd
from . import events as ev
from . import person
from .backend import Element, Frame, Result
from .desktop_backend import _element, _wire_event, neutral_name  # noqa: F401 (neutral_name: kept for importers)
from .local import (DRIVE_OFF, LOCAL_DESKTOP_OPEN, OPEN_REFUSED, SETTING, UNKNOWN_FOCUS, Check, Cut,  # noqa: F401
                    LocalBackend, LocalDesktop, LocalError, Refused, ancestors, drive_enabled, host_pids)

ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = ROOT / "deploy" / "desktop" / "desk-helper"
WINDOW_DEPTH = 3                # how deep under a top-level window its client (WM_STATE, _NET_WM_PID) is looked for
# X events that change which window is where (SubstructureNotify on the root): one during a capture means a window
# (a pop-up) may have been mapped over the app and gone again between the two snapshots: the frame is black.
STRUCTURE_EVENTS = ("MapNotify", "UnmapNotify", "ConfigureNotify", "CreateNotify", "DestroyNotify", "ReparentNotify",
                    "CirculateNotify", "GravityNotify")


# ------------------------------------------------------------------------------------------------ libraries
@dataclass(frozen=True)
class Library:
    name: str
    module: str
    debian: str                  # the Debian/Ubuntu packages
    pip: str                     # the same for a virtualenv without system packages
    meaning: str


LIBRARIES: tuple[Library, ...] = (
    Library("python3-xlib", "Xlib", "python3-xlib", "python-xlib",
            "the screen, the windows, XTest input and the XInput2 input monitor"),
    Library("python3-gi (Atspi 2.0)", "gi", "python3-gi gir1.2-atspi-2.0 at-spi2-core", "PyGObject",
            "the accessibility tree (the element table, pressing and typing into elements)"),
)


def missing_fix(lib: Library) -> str:
    return (f"install {lib.debian} (`sudo apt install {lib.debian}`); Scout's virtualenv sees them only when it was "
            f"made with --system-site-packages, otherwise `pip install {lib.pip}` in it")


def session_problem(environ: dict | None = None, platform: str | None = None) -> LocalError | None:
    """Why this machine's session cannot be a local desktop now, or None: Linux, an X11 session, a DISPLAY."""
    env = os.environ if environ is None else environ
    plat = platform or sys.platform
    if not plat.startswith("linux"):
        return LocalError(f"the X11 desktop is a Linux session; this machine is {plat}",
                          "on a Mac, --desktop local uses your Mac's own backend (scout/computer/local_mac.py, V2 C12); "
                          "elsewhere use the VM's disposable desktop (no --desktop local)")
    if env.get("WAYLAND_DISPLAY") or str(env.get("XDG_SESSION_TYPE", "")).lower() == "wayland":
        return LocalError("this is a Wayland session: Scout's local desktop needs X11 (Wayland, through the desktop "
                          "portals, is V2 C13, later)",
                          "log out and choose an X11 (Xorg) session at the login screen, or use the VM's desktop")
    if not env.get("DISPLAY"):
        return LocalError("no X11 display: DISPLAY is not set (Scout must run inside your desktop session)",
                          "run Scout from a terminal in your X11 desktop session")
    return None


# ------------------------------------------------------------------------------------------------ desk-helper
_HELPER: Any = None


def helper() -> Any:
    """deploy/desktop/desk-helper as a module (it has no .py ending: it is a command in the desktop image)."""
    global _HELPER
    if _HELPER is None:
        mod = sys.modules.get("desk_helper")
        if mod is None or Path(getattr(mod, "__file__", "")).resolve() != HELPER_PATH.resolve():
            loader = importlib.machinery.SourceFileLoader("desk_helper", str(HELPER_PATH))
            spec = importlib.util.spec_from_loader("desk_helper", loader)
            mod = importlib.util.module_from_spec(spec)
            sys.modules["desk_helper"] = mod
            loader.exec_module(mod)
        _HELPER = mod
    return _HELPER


# ------------------------------------------------------------------------------------------------ processes
def proc_stat(pid: int, proc: Path = Path("/proc")) -> list[str] | None:
    """/proc/<pid>/stat's fields from the state on (the command name, which may hold spaces and brackets, is cut at
    its last ")")."""
    try:
        raw = (proc / str(int(pid)) / "stat").read_text()
    except (OSError, ValueError):
        return None
    _, sep, rest = raw.rpartition(")")
    return rest.split() if sep else None


class ProcProbe:
    """A process's start time from /proc (clock ticks since boot, field 22): a reused pid has another one."""

    def __init__(self, proc: Path = Path("/proc")):
        self.proc = proc

    def start_time(self, pid: int) -> str | None:
        fields = proc_stat(pid, self.proc)
        return fields[19] if fields and len(fields) > 19 else None

    def parent(self, pid: int) -> int | None:
        fields = proc_stat(pid, self.proc)
        try:
            return int(fields[1]) if fields else None
        except (ValueError, IndexError):
            return None


# ------------------------------------------------------------------------------------------------ X11 (OS layer)
class X11Local:
    """This session's X server: desk-helper's `X11Screen` (pixels, XTest input) and the windows by their owners.
    Fakes in tests stand in for it with the same methods."""

    def __init__(self, screen: Any):
        self.x = screen
        self._res: bool | None = None          # the X-Resource extension (a window's owner), once known
        self._changes = 0                      # structure events seen on the root (`structure_serial`)
        self._watching = False

    @classmethod
    def open(cls, display: str | None = None) -> "X11Local":
        try:
            import Xlib  # noqa: F401
        except ImportError as e:
            raise LocalError(f"python3-xlib is missing ({e})", missing_fix(LIBRARIES[0])) from None
        mod = helper()
        try:
            local = cls(mod.X11Screen(display))
        except mod.Refusal as e:
            raise LocalError(f"cannot use the X display {display or os.environ.get('DISPLAY')}: {e}",
                             "run Scout inside your X11 session; the X server needs the XTest extension") from None
        if not local.has_res():
            raise LocalError("the X server has no X-Resource extension, so which app owns a window cannot be told "
                             "from what the app itself claims (_NET_WM_PID)",
                             "Xorg has X-Resource built in: update the X server (a remote X display cannot be used)")
        local.watch()
        return local

    def has_res(self) -> bool:
        try:
            from Xlib.ext import res
            self._res = bool(self.x.d.has_extension(res.extname))
        except Exception:  # noqa: BLE001
            self._res = False
        return self._res

    # -- structure changes (C11 #4)
    def watch(self) -> None:
        """Listen for SubstructureNotify on the root (on the screen's own connection: only counted, never acted on)."""
        try:
            self.x.root.change_attributes(event_mask=self.x.X.SubstructureNotifyMask)
            self.x.d.sync()
            self._watching = True
        except Exception:  # noqa: BLE001 - not watching: `structure_serial` says None (frames black)
            self._watching = False

    def structure_serial(self) -> int | None:
        """How many structure events the root has seen so far (every one the server sent before this call: a
        round trip first), or None when that cannot be known."""
        if not self._watching:
            return None
        X = self.x.X
        kinds = {getattr(X, n) for n in STRUCTURE_EVENTS if hasattr(X, n)}
        d = self.x.d
        try:
            d.sync()
            while d.pending_events():
                if d.next_event().type in kinds:
                    self._changes += 1
        except Exception:  # noqa: BLE001
            return None
        return self._changes

    def input_focus_pid(self) -> int | None:
        """The process of the client that holds the X input focus (where keys really go), by X-Resource; None when
        nothing or the root has it, or the server cannot say."""
        try:
            focus = self.x.d.get_input_focus().focus
        except Exception:  # noqa: BLE001
            return None
        if focus is None or isinstance(focus, int) or int(getattr(focus, "id", 0)) == int(self.x.root.id):
            return None
        return self._res_pid(focus)

    def __getattr__(self, name: str) -> Any:                # size, grab, motion, button, key, keysym, sync …
        return getattr(self.x, name)

    def pointer(self) -> tuple[int, int]:
        p = self.x.root.query_pointer()
        return int(p.root_x), int(p.root_y)

    def _prop(self, w: Any, name: str) -> Any:
        try:
            p = w.get_full_property(self.x.d.intern_atom(name), self.x.X.AnyPropertyType)
            return p.value if p is not None else None
        except Exception:  # noqa: BLE001: a window that went away meanwhile
            return None

    def _res_pid(self, w: Any) -> int | None:
        """The pid of the X client that made a window, from the X-Resource extension (a pop-up menu often has no
        _NET_WM_PID); None when the server cannot say."""
        if self._res is False:
            return None
        try:
            from Xlib.ext import res
            if self._res is None:
                self._res = bool(self.x.d.has_extension(res.extname))
                if not self._res:
                    return None
            got = self.x.d.res_query_client_ids([{"client": int(w.id), "mask": res.LocalClientPIDMask}])
            for i in got.ids:
                if i.spec.mask & res.LocalClientPIDMask and len(i.value):
                    return int(i.value[0]) or None
        except Exception:  # noqa: BLE001 - unknown: the window counts as another app's (blacked out)
            return None
        return None

    def _client(self, w: Any, depth: int = 0) -> Any:
        """The client window under a top-level one (the one with WM_STATE or _NET_WM_PID), or None."""
        if self._prop(w, "WM_STATE") is not None or self._prop(w, "_NET_WM_PID") is not None:
            return w
        if depth >= WINDOW_DEPTH:
            return None
        try:
            kids = w.query_tree().children
        except Exception:  # noqa: BLE001
            return None
        for k in kids:
            found = self._client(k, depth + 1)
            if found is not None:
                return found
        return None

    def snapshot(self) -> tuple[list[bnd.Window], int | None]:
        """Every top-level window bottom to top (the root's children: override-redirect menus and pop-ups too), with
        its owner's pid, and the id of the window in front (_NET_ACTIVE_WINDOW, else the input focus)."""
        X = self.x.X
        root = self.x.root
        out: list[bnd.Window] = []
        frames: dict[int, int] = {}
        for top in root.query_tree().children:
            try:
                attrs = top.get_attributes()
                geo = top.get_geometry()
            except Exception:  # noqa: BLE001: gone meanwhile
                continue
            viewable = attrs.map_state == X.IsViewable
            client = self._client(top) if viewable else None
            pid = None
            title, app, aliases = "", "", ()
            if viewable:
                # The owner by the X server's own account (X-Resource: the client that made the window), never the
                # client's word: a _NET_WM_PID that disagrees makes the owner unknown (blacked out, never bound).
                pid = self._res_pid(client if client is not None else top)
                raw = self._prop(client, "_NET_WM_PID") if client is not None else None
                claimed = int(raw[0]) if raw is not None and len(raw) and int(raw[0]) > 0 else None
                if pid is not None and claimed is not None and claimed != pid:
                    pid = None
            if client is not None:
                try:
                    name = self._prop(client, "_NET_WM_NAME") or client.get_wm_name() or ""
                    title = name.decode("utf-8", "replace") if isinstance(name, bytes) else str(name)
                    cls_ = client.get_wm_class() or ("", "")
                    app, aliases = (cls_[-1] or cls_[0]), tuple(n for n in cls_[:-1] if n)
                except Exception:  # noqa: BLE001
                    pass
            wid = int(client.id if client is not None else top.id)
            frames[int(top.id)] = wid
            out.append(bnd.Window(wid, pid, (int(geo.x), int(geo.y), int(geo.width) + 2 * int(geo.border_width),
                                             int(geo.height) + 2 * int(geo.border_width)),
                                  viewable, app, title[:200], aliases))
        active = self._prop(root, "_NET_ACTIVE_WINDOW")
        front = int(active[0]) if active is not None and len(active) and int(active[0]) else None
        if front is None:
            try:
                focus = self.x.d.get_input_focus().focus
                w = focus
                while w is not None and not isinstance(w, int) and int(w.id) != int(root.id):
                    if int(w.id) in frames:
                        front = frames[int(w.id)]
                        break
                    w = w.query_tree().parent
            except Exception:  # noqa: BLE001
                front = None
        elif front not in {w.id for w in out}:
            front = frames.get(front, front)
        return out, front


class AtspiLocal:
    """desk-helper's `AtspiBus` on this session's accessibility bus, and the pid of each app."""

    def __init__(self, bus: Any):
        self.b = bus

    @classmethod
    def open(cls) -> "AtspiLocal":
        try:
            import gi  # noqa: F401
        except ImportError as e:
            raise LocalError(f"python3-gi is missing ({e})", missing_fix(LIBRARIES[1])) from None
        mod = helper()
        try:
            return cls(mod.AtspiBus())
        except mod.Refusal as e:
            raise LocalError(f"the accessibility bus cannot be used: {str(e).split(': ', 1)[-1]}",
                             f"{missing_fix(LIBRARIES[1])}; make sure your desktop runs at-spi2 (GNOME, KDE, Xfce "
                             "and MATE do; `gsettings set org.gnome.desktop.interface toolkit-accessibility true` on "
                             "GNOME)") from None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.b, name)

    def process_id(self, app: Any) -> int | None:
        try:
            return int(app.get_process_id())
        except Exception:  # noqa: BLE001
            return None


class BoundBus:
    """A bus that shows only the bound app: `apps()` gives the AT-SPI apps of that pid (an app whose pid cannot be
    read is not shown); everything else is the bus's own."""

    def __init__(self, bus: Any, pid: int):
        self.bus, self.pid = bus, pid

    def apps(self) -> list:
        out = []
        for a in self.bus.apps():
            try:
                pid = self.bus.process_id(a)
            except Exception:  # noqa: BLE001
                pid = None
            if pid == self.pid:
                out.append(a)
        return out

    def __getattr__(self, name: str) -> Any:
        return getattr(self.bus, name)


# ------------------------------------------------------------------------------------------------ the input monitor
XI_RAW_KEY_PRESS, XI_RAW_KEY_RELEASE, XI_RAW_BUTTON_PRESS, XI_RAW_BUTTON_RELEASE, XI_RAW_MOTION = 13, 14, 15, 16, 17
SCROLL_BUTTONS = (4, 5, 6, 7)


def from_raw(evtype: int, detail: int, sourceid: int, escape: frozenset[int], xtest: frozenset[int],
             at: float) -> person.InputEvent | None:
    """One XInput2 raw event as an InputEvent (Freefall monitor.rs `from_raw`): an XTest device's is Scout's own."""
    own = sourceid in xtest
    if evtype == XI_RAW_KEY_PRESS:
        return person.InputEvent("key_down", at, escape=detail in escape, own=own)
    if evtype == XI_RAW_KEY_RELEASE:
        return person.InputEvent("key_up", at, own=own)
    if evtype == XI_RAW_BUTTON_PRESS:
        return person.InputEvent("scroll" if detail in SCROLL_BUTTONS else "button_down", at, own=own)
    if evtype == XI_RAW_BUTTON_RELEASE:
        return None if detail in SCROLL_BUTTONS else person.InputEvent("button_up", at, own=own)
    if evtype == XI_RAW_MOTION:
        return person.InputEvent("move", at, own=own)
    return None


def is_xtest_device(name: str) -> bool:
    return "XTEST" in str(name)


class XInputSource:
    """XInput2 raw events on the root window, on a connection of its own, in its own thread; listen only."""
    name = "x11-xinput2"

    def __init__(self, display: str | None = None, clock: Callable[[], float] = time.monotonic):
        self.display_name = display
        self.clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.d: Any = None

    def start(self, push: Callable[[person.InputEvent], Any], died: Callable[[str], Any]) -> None:
        try:
            from Xlib import XK, display as xdisplay
            from Xlib.ext import xinput
        except ImportError as e:
            raise LocalError(f"python3-xlib is missing ({e})", missing_fix(LIBRARIES[0])) from None
        try:
            d = xdisplay.Display(self.display_name)
            if not d.query_extension("XInputExtension").present:
                raise LocalError("the X server has no XInput extension", "XInput2 is part of every Xorg server: "
                                 "update it")
            version = d.xinput_query_version()
            if (version.major_version, version.minor_version) < (2, 0):
                raise LocalError(f"the X server's XInput is {version.major_version}.{version.minor_version}; the "
                                 "monitor needs 2.0", "update the X server")
            devices = d.xinput_query_device(xinput.AllDevices).devices
            xtest = frozenset(int(dev.deviceid) for dev in devices if is_xtest_device(dev.name))
            esc_sym = XK.string_to_keysym("Escape")
            first = d.display.info.min_keycode
            mapping = d.get_keyboard_mapping(first, d.display.info.max_keycode - first + 1)
            escape = frozenset(first + i for i, row in enumerate(mapping) if esc_sym in tuple(row))
            mask = (xinput.RawKeyPressMask | xinput.RawKeyReleaseMask | xinput.RawButtonPressMask
                    | xinput.RawButtonReleaseMask | xinput.RawMotionMask)
            d.screen().root.xinput_select_events([(xinput.AllMasterDevices, mask)])
            d.flush()
        except LocalError:
            raise
        except Exception as e:  # noqa: BLE001
            raise LocalError(f"the input monitor could not listen to the X server ({type(e).__name__}: {e})",
                             "run Scout inside your X11 session") from None
        if not xtest:
            d.close()
            raise LocalError("the X server lists no XTest device, so Scout's own events could not be told from yours",
                             "the XTest extension is part of every Xorg server: update it")
        self.d = d
        opcode = d.query_extension("XInputExtension").major_opcode
        self._thread = threading.Thread(target=self.listen, args=(d, opcode, escape, xtest, push, died),
                                        name="scout-person-input", daemon=True)
        self._thread.start()

    def listen(self, d: Any, opcode: int, escape: frozenset[int], xtest: frozenset[int],
               push: Callable[[person.InputEvent], Any], died: Callable[[str], Any]) -> None:
        """Read raw events until stopped; an end of the connection (or any error) is `died` unless stopped."""
        why = "the X connection ended"
        try:
            fd = d.fileno()
            while not self._stop.is_set():
                ready, _, _ = select.select([fd], [], [], 0.2)
                if not ready and not d.pending_events():
                    continue
                while d.pending_events():
                    e = d.next_event()
                    if getattr(e, "extension", None) != opcode:
                        continue
                    data = e.data if isinstance(e.data, (bytes, bytearray)) else b""
                    if len(data) < 12:
                        continue
                    _dev, _t, detail, source = struct.unpack("=HIIH", bytes(data[:12]))
                    got = from_raw(int(e.evtype), detail, source, escape, xtest, self.clock())
                    if got is not None:
                        push(got)
        except Exception as e:  # noqa: BLE001
            why = f"{type(e).__name__}: {e}"
        if not self._stop.is_set():
            died(why)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(1.0)
        try:
            if self.d is not None:
                self.d.close()
        except Exception:  # noqa: BLE001
            pass


def expected_events(piece: dict) -> list[str]:
    """The raw events the X server reports for one piece Scout posts through XTest (a key may bring Shift with it,
    a scroll is wheel clicks), by the monitor's kinds: what `PersonMonitor.expect` lets count as Scout's own."""
    t = piece.get("t")
    if t == "move":
        return ["move"] * 2
    if t in ("down", "up"):
        return ["button_down" if t == "down" else "button_up"]
    if t in ("key_down", "key_up"):
        return [t] * 2
    if t == "text":
        return ["key_down", "key_down", "key_up", "key_up"] * max(1, len(str(piece.get("s") or "")))
    if t == "scroll":
        clicks = helper().scroll_clicks(int(piece.get("dx", 0)), int(piece.get("dy", 0)))
        return ["scroll"] * sum(n for _, n in clicks)
    return []


# ------------------------------------------------------------------------------------------------ desktop shortcuts
@dataclass(frozen=True)
class SystemShortcut:
    """A chord the window manager or the X server takes (never the app in front), by the key table's names: the
    chord holds these keys (and maybe more). Refused before its first key goes down."""
    keys: frozenset[str]
    what: str


def _sys(what: str, *keys: str) -> SystemShortcut:
    return SystemShortcut(frozenset(keys), what)


SYSTEM_SHORTCUTS: tuple[SystemShortcut, ...] = (
    _sys("is the window manager's (Super: the overview, the launcher, every Super shortcut)", "cmd"),
    _sys("switches to another window or app", "alt", "tab"),
    _sys("switches to another window of the app (the window manager's)", "alt", "`"),
    _sys("switches to another window", "alt", "escape"),
    _sys("opens the window menu", "alt", "space"),
    _sys("opens the desktop's application menu", "ctrl", "escape"),
    _sys("is the desktop's (a terminal, the lock screen, log out, workspaces, a virtual console, killing the X "
         "server)", "ctrl", "alt"),
    *(_sys("is the window manager's (its menu, the run dialog, closing, moving, resizing a window)", "alt", f"f{n}")
      for n in range(1, 13)),
)


def system_shortcut(held: frozenset[str]) -> SystemShortcut | None:
    """The first of SYSTEM_SHORTCUTS whose keys are all down."""
    return next((sc for sc in SYSTEM_SHORTCUTS if sc.keys <= held), None)


# ------------------------------------------------------------------------------------------------ the backend
class LocalX11Backend(LocalBackend):
    """A person's own X11 session, bound to one app (scout/computer/local.py's `LocalBackend` holds what every
    platform shares). The OS layer (`screen`, `bus`, `source`, `probe`) is made at `connect` unless given (tests give
    fakes)."""
    name = "local-x11"
    platform = "linux"
    disposable = False                    # a person's own desktop, never: C3's terminal rules ask the person

    def __init__(self, *, screen: Any = None, bus: Any = None, **kw: Any):
        super().__init__(**kw)
        self.screen, self.bus = screen, bus
        self.helper: Any = None

    @property
    def os_errors(self) -> tuple[type[BaseException], ...]:      # desk-helper's refusal of one event
        return (Refused, helper().Refusal)

    def _connect(self) -> None:
        if self.screen is None:                  # a given (fake) screen means no real session is needed
            problem = session_problem(self.environ, self.os_platform)
            if problem is not None:
                raise problem
        self._drive_setting()
        self.probe = self.probe or ProcProbe()
        if self.own_pids is None:
            self.own_pids = host_pids(self.probe, self.environ, self.run)
        self.screen = self.screen or X11Local.open()
        self.bus = self.bus or AtspiLocal.open()
        windows, front = self.screen.snapshot()
        chosen = self._bind(windows, front)
        self._start_monitor(lambda: XInputSource(clock=self.clock))
        # An XTest device's events are Scout's only when Scout posted them (C11 #8): a person's remote-control client
        # posts through XTest too. Each piece Scout sends is announced to the monitor first (`_send`).
        self.monitor.match_own = True
        self.helper = helper().Helper(screen=self.screen, bus=BoundBus(self.bus, chosen.process.pid),
                                      clock=self.clock, sleep=self.sleep)

    # -- the OS hooks
    def _snapshot(self) -> tuple[list[bnd.Window], int | None]:
        return self.screen.snapshot()

    def _screen_rect(self) -> bnd.Rect:
        w, h = self.screen.size()
        return (0, 0, int(w), int(h))

    def _can_send(self) -> bool:
        return self.helper is not None and self.screen is not None

    def _pieces(self, e: ev.Event) -> list[dict]:
        if isinstance(e, ev.Text):                      # one character at a time: a pause cuts typing at once
            return [{"t": "text", "s": ch} for ch in e.text]
        w = _wire_event(e, self.platform)
        if isinstance(w, Result):
            raise Cut(w.error or "this event cannot be posted here")
        return [w]

    def _send(self, piece: dict) -> None:
        if self.monitor is not None:
            self.monitor.expect(expected_events(piece))
        self.helper._post_one(piece)

    def _flush(self) -> None:
        self.screen.sync()

    def _pointer(self) -> tuple[float, float]:
        return self.screen.pointer()

    def _lookup(self, element: Element) -> tuple[Any, dict] | Result:
        mod = helper()
        want = {"id": element.id, "role": element.role, "name": element.name, "rect": list(element.rect),
                "enabled": element.enabled, "password": element.password}
        try:
            listed = self.helper._find(want)
        except mod.Refusal as e:
            return Result.fail(str(e), e.code)
        return listed.obj, listed.entry

    def _press(self, obj: Any) -> bool:
        bus = self.helper.bus
        index = helper().press_index(bus.action_names(obj))
        if index is None:
            return False
        self._check_now()                               # the person, the binding: just before the action
        return bool(bus.do_action(obj, index))

    def _focus(self, obj: Any) -> bool:
        self._check_now()
        return bool(self.helper.bus.grab_focus(obj))

    def _insert(self, obj: Any, text: str, entry: dict) -> str | None:
        bus = self.helper.bus
        n = bus.info(obj)
        if helper().is_password(n):
            raise Refused("typing into a password field is refused", "refused")
        if "EditableText" not in n.interfaces:
            return None
        self._check_now()
        return "ax-insert" if bus.insert_text(obj, text) else None

    def _system_shortcut(self, held: frozenset[str]) -> str | None:
        sc = system_shortcut(held)
        return sc.what if sc is not None else None

    def _keyboard_problem(self, view: bnd.View) -> str | None:
        """X11's own input focus (where keys really go, whatever _NET_ACTIVE_WINDOW says) must be a window of the
        bound process, by the X server's own account (X-Resource), never a client's word."""
        reader = getattr(self.screen, "input_focus_pid", None)
        try:
            pid = reader() if callable(reader) else None
        except Exception:  # noqa: BLE001
            pid = None
        if pid is None:
            return "the X server cannot say which client has the keyboard focus: keys are refused"
        if pid != self.binding.process.pid:
            return (f"the keyboard focus is in another app's window, not {view.app}'s (keys would go there): refused; "
                    f"the person brings {view.app} to the front")
        return None

    def _focused_field(self) -> dict | str | None:
        mod = helper()
        try:
            found, partial = self.helper.walk()
        except mod.Refusal:
            return UNKNOWN_FOCUS
        focused = [e for _, e in found if e.get("focused")]
        if focused:
            return {"rect": focused[0]["rect"], "password": bool(focused[0].get("password"))}
        return UNKNOWN_FOCUS if partial else None

    # -- the seam
    def _capture(self, timeout: float) -> Frame:
        mod = helper()
        reader = getattr(self.screen, "structure_serial", None)
        with self._guard():
            first = reader() if callable(reader) else None
            before = self.view()
            data, w, h, fmt = self.screen.grab()
            after = self.view()
            last = reader() if callable(reader) else None
        # The root window's pixels are the app's only where no other window was over it during the grab: the windows
        # the same before and after, and no window mapped, moved or gone in between (a pop-up that came and went).
        # Unknown: nothing shown (C11 #4).
        steady = first is not None and first == last
        keep = after.keep if before.same(after) and steady else ()
        rgb = bnd.mask_rgb(mod.to_rgb(data, w, h, fmt), w, h, keep)
        return Frame(mod.png(rgb, w, h), w, h)

    def _elements(self, timeout: float) -> list[Element] | Result:
        v = self.view()
        if v.state in (bnd.GONE, bnd.NO_WINDOW):
            self.partial = f"{v.reason}; {v.fix}"
            return []
        mod = helper()
        with self._guard():
            try:
                got = self.helper.op_elements({})
            except mod.Refusal as e:
                return Result.fail(f"{self.name}: {e}" + (f"; fix: {e.fix}" if e.fix else ""), e.code)
            table, hidden_focus = [], False
            for d in got["elements"]:
                x, y, w, h = d["rect"]
                if bnd.contains(v.keep, x + w // 2, y + h // 2):
                    table.append(d)
                else:                                  # covered by another window: not shown, not listed
                    self.helper.listed.pop(d["id"], None)
                    hidden_focus = hidden_focus or bool(d.get("focused"))
        notes = [got.get("partial")] + ([f"{v.reason}: acting is refused until it is"] if not v.acting else []) + \
            (["the field with the focus is covered by another window: keys are refused until it is shown"]
             if hidden_focus else [])
        self.partial = "; ".join(n for n in notes if n) or None
        return [_element(d) for d in table]


# ------------------------------------------------------------------------------------------------ startup checks
def preflight(environ: dict | None = None, platform: str | None = None, *,
              open_screen: Callable[[], Any] | None = None, open_bus: Callable[[], Any] | None = None,
              open_source: Callable[[], Any] | None = None) -> list[Check]:
    """`scout doctor`'s checks of the local desktop, in order (the first failure ends them): the session (Linux,
    X11, not Wayland), the X display, the accessibility bus, the input monitor, SCOUT_COMPUTER_DRIVE. Nothing is bound
    and no input is posted; the monitor listens for a moment and stops."""
    out: list[Check] = []
    problem = session_problem(environ, platform)
    if problem is not None:
        return [Check("x11-session", False, problem.cause, problem.fix)]
    env = os.environ if environ is None else environ
    out.append(Check("x11-session", True, f"an X11 session on DISPLAY={env.get('DISPLAY')}"))
    try:
        screen = (open_screen or X11Local.open)()
        w, h = screen.size()
        out.append(Check("x11-display", True, f"the X display answers ({w}x{h}, XTest present)"))
    except LocalError as e:
        return out + [Check("x11-display", False, e.cause, e.fix)]
    try:
        bus = (open_bus or AtspiLocal.open)()
        apps = len(bus.apps())
        out.append(Check("accessibility", True, f"the accessibility bus answers ({apps} app(s) on it)"))
    except LocalError as e:
        return out + [Check("accessibility", False, e.cause, e.fix)]
    try:
        src = (open_source or XInputSource)()
        src.start(lambda e: None, lambda why: None)
        src.stop()
        out.append(Check("input-monitor", True, "XInput2 raw events can be listened to; the XTest device is known "
                                                "(Scout's own events are told from yours)"))
    except LocalError as e:
        return out + [Check("input-monitor", False, e.cause, e.fix)]
    try:
        drive = drive_enabled(environ)
        out.append(Check("drive", True, "SCOUT_COMPUTER_DRIVE=yes: real pointer and keyboard events on" if drive else
                                        "elements only (SCOUT_COMPUTER_DRIVE is not yes)"))
    except ValueError as e:
        out.append(Check("drive", False, str(e).split(". Fix:")[0], "set SCOUT_COMPUTER_DRIVE to yes or no in .env"))
    return out
